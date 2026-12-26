import { useMemo, useRef, useState } from 'react'
import { abortOtaTransfer, flashOtaRelease, uploadOtaFirmware } from '../api/client'
import type {
  AuthSession,
  OtaReleaseInfo,
  OtaStatusResponse,
  PendingConfirmation,
  TelemetryData,
} from '../types/scada'
import { formatFirmwareVersion } from '../types/scada'

interface OtaManagerPanelProps {
  telemetry: TelemetryData | null
  session: AuthSession | null
  otaStatus: OtaStatusResponse | null
  pollingFast: boolean
  onRefreshOta: () => Promise<void>
  onTriggerFastPoll: () => void
  onRequestOtaConfirmation: (confirm: PendingConfirmation) => void
  onNotify: (tone: 'info' | 'warning' | 'error', title: string, detail: string) => void
}

const OTA_MIN_BYTES = 256
const OTA_MAX_BYTES = 131_072 // 128 KB Sector 6 slot
const SEMVER_RE = /^v?(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/i

const PIPELINE_STEPS = [
  { key: 'ERASING', label: 'Erase' },
  { key: 'TRANSFERRING', label: 'Stream' },
  { key: 'VERIFYING', label: 'Verify' },
  { key: 'REBOOTING', label: 'Reboot' },
  { key: 'COMPLETE', label: 'Confirm' },
] as const

type BadgeTone = 'neutral' | 'blue' | 'rollback' | 'crit'

function resolveBootloaderBadge(
  otaState: string,
  phase: string,
  inProgress: boolean,
): { label: string; tone: BadgeTone } {
  const upperPhase = phase.toUpperCase()
  const upperState = otaState.toUpperCase()

  if (inProgress) {
    if (upperPhase === 'VERIFYING') return { label: 'VERIFYING', tone: 'blue' }
    if (upperPhase === 'REBOOTING') return { label: 'REBOOTING', tone: 'blue' }
    if (upperPhase === 'ERASING' || upperPhase === 'TRANSFERRING') {
      return { label: 'RECEIVING', tone: 'blue' }
    }
  }

  switch (upperState) {
    case 'CONFIRMED':
      return { label: 'CONFIRMED', tone: 'neutral' }
    case 'IDLE':
      return { label: 'IDLE', tone: 'neutral' }
    case 'READY':
      return { label: 'STAGED', tone: 'neutral' }
    case 'RECEIVING':
      return { label: 'RECEIVING', tone: 'blue' }
    case 'PENDING_INSTALL':
      return { label: 'PENDING_INSTALL', tone: 'blue' }
    case 'PENDING_CONFIRM':
      return { label: 'PENDING_CONFIRM', tone: 'blue' }
    case 'ROLLED_BACK':
      return { label: 'ROLLED_BACK', tone: 'rollback' }
    default:
      return { label: upperState || 'UNKNOWN', tone: 'neutral' }
  }
}

function resolvePhaseDisplay(
  phase: string,
  otaState: string,
): { label: string; tone: 'neutral' | 'blue' | 'warn' | 'crit' } {
  const upper = phase.toUpperCase()
  const stateUpper = otaState.toUpperCase()
  switch (upper) {
    case 'ERASING':
      return { label: 'ERASING S6', tone: 'blue' }
    case 'TRANSFERRING':
      return { label: 'STREAMING', tone: 'blue' }
    case 'VERIFYING':
      return { label: 'VERIFYING', tone: 'blue' }
    case 'REBOOTING':
      return { label: 'REBOOTING', tone: 'blue' }
    case 'COMPLETE':
      if (stateUpper === 'ROLLED_BACK') return { label: 'ROLLED BACK', tone: 'warn' }
      if (stateUpper === 'READY') return { label: 'STAGED (S6)', tone: 'neutral' }
      return { label: 'CONFIRMED', tone: 'neutral' }
    case 'FAILED':
      return { label: 'FAILED', tone: 'crit' }
    case 'ABORTED':
      return { label: 'ABORTED', tone: 'warn' }
    default:
      return { label: 'IDLE', tone: 'neutral' }
  }
}

function getPipelineStepStatus(
  stepIdx: number,
  phase: string,
  otaState: string,
  percent: number,
): 'pending' | 'active' | 'done' | 'error' {
  const upper = phase.toUpperCase()
  const stateUpper = otaState.toUpperCase()

  if (upper === 'ERASING') return stepIdx === 0 ? 'active' : 'pending'
  if (upper === 'TRANSFERRING') {
    if (stepIdx === 0) return 'done'
    if (stepIdx === 1) return 'active'
    return 'pending'
  }
  if (upper === 'VERIFYING') {
    if (stepIdx < 2) return 'done'
    if (stepIdx === 2) return 'active'
    return 'pending'
  }
  if (upper === 'REBOOTING') {
    if (stepIdx < 3) return 'done'
    if (stepIdx === 3) return 'active'
    return 'pending'
  }
  if (upper === 'COMPLETE') {
    if (stateUpper === 'ROLLED_BACK') return stepIdx === 4 ? 'error' : 'done'
    if (stateUpper === 'READY') return stepIdx <= 2 ? 'done' : 'pending'
    return 'done'
  }
  if (upper === 'FAILED' || upper === 'ABORTED') {
    const failedIdx = percent >= 100 ? 2 : percent > 0 ? 1 : 0
    if (stepIdx < failedIdx) return 'done'
    if (stepIdx === failedIdx) return 'error'
    return 'pending'
  }
  return 'pending'
}

function extractVersionFromFilename(filename: string): string | null {
  const match = filename.match(/v?(\d+\.\d+\.\d+)/i)
  return match ? match[1] : null
}

function normalizeSemver(raw: string): string | null {
  const match = raw.trim().match(SEMVER_RE)
  if (!match) return null
  const major = Number(match[1])
  const minor = Number(match[2])
  const patch = Number(match[3])
  if (major > 255 || minor > 255 || patch > 255) return null
  return `${major}.${minor}.${patch}`
}

function compactSlotAddr(raw: string, fallback: string): string {
  const addrMatch = raw.match(/0x[0-9a-fA-F]+/)
  const sizeMatch = raw.match(/\((\d+\s*KB)\)/i)
  if (addrMatch && sizeMatch) {
    return `${addrMatch[0]} · ${sizeMatch[1].replace(/\s+/g, '')}`
  }
  return fallback
}

export function OtaManagerPanel({
  telemetry,
  session,
  otaStatus,
  pollingFast,
  onRefreshOta,
  onTriggerFastPoll,
  onRequestOtaConfirmation,
  onNotify,
}: OtaManagerPanelProps) {
  const [userSelectedRelease, setUserSelectedRelease] = useState<string | null>(null)
  const [uploadFile, setUploadFile] = useState<File | null>(null)
  const [uploadVersion, setUploadVersion] = useState<string>('')
  const [autoApply, setAutoApply] = useState<boolean>(true)
  const [customOpen, setCustomOpen] = useState<boolean>(false)
  const [refreshing, setRefreshing] = useState<boolean>(false)
  const [aborting, setAborting] = useState<boolean>(false)

  const fileInputRef = useRef<HTMLInputElement | null>(null)

  const canDeploy = session !== null && session.role !== 'VIEWER'
  const inProgress = Boolean(otaStatus?.in_progress)
  const plantReachable = otaStatus?.plant_reachable ?? false
  const mcuOnline = otaStatus?.mcu_online ?? false
  const activeVersion = otaStatus?.active_version ?? null
  const otaState = otaStatus?.ota_state ?? 'IDLE'
  const phase = otaStatus?.phase ?? 'IDLE'
  const bootAttempts = otaStatus?.boot_attempts ?? 0
  const rollbackCount = otaStatus?.rollback_count ?? 0
  const activeShaPrefix = otaStatus?.active_sha256_prefix ?? ''
  const activeCrcHex = otaStatus?.active_crc32_hex ?? ''

  const pumpActive = telemetry?.pump_cmd ?? false
  const valveActive = telemetry?.valve_cmd ?? false
  const fsmState = telemetry?.fsm_state ?? null
  const actuatorsActive = pumpActive || valveActive
  const telemetrySafe =
    telemetry !== null
      ? !actuatorsActive && (fsmState === 'AUTO_IDLE' || fsmState === 'FAULT_LATCHED')
      : null
  const safeToApply = telemetrySafe !== null ? telemetrySafe : (otaStatus?.safe_to_apply ?? false)

  const releases = useMemo(() => otaStatus?.releases ?? [], [otaStatus?.releases])

  const selectedRelease: OtaReleaseInfo | null = useMemo(() => {
    if (releases.length === 0) return null
    if (userSelectedRelease) {
      const found = releases.find((r) => r.filename === userSelectedRelease)
      if (found) return found
    }
    const upgradeCandidate = releases.find(
      (r) => r.valid_vector_table && !r.is_test_rollback && r.version !== activeVersion,
    )
    if (upgradeCandidate) return upgradeCandidate
    const firstValid = releases.find((r) => r.valid_vector_table)
    return firstValid ?? releases[0]
  }, [releases, userSelectedRelease, activeVersion])

  const stateBadge = resolveBootloaderBadge(otaState, phase, inProgress)
  const phaseDisplay = resolvePhaseDisplay(phase, otaState)
  const showTransferPanel = inProgress || phase.toUpperCase() !== 'IDLE'

  const percent = Math.max(0, Math.min(100, otaStatus?.percent ?? 0))
  const bytesSent = otaStatus?.bytes_sent ?? 0
  const totalBytes = otaStatus?.total_bytes ?? 0
  const chunksSent = otaStatus?.chunks_sent ?? 0
  const totalChunks = otaStatus?.total_chunks ?? 0
  const retries = otaStatus?.retries ?? 0
  const elapsedS = otaStatus?.elapsed_s ?? 0
  const rebootTransitionS = otaStatus?.reboot_transition_s ?? null

  const flashLayout = {
    bootloader: otaStatus?.flash_layout?.bootloader ?? 'Sector 0 @ 0x08000000 (16 KB)',
    metadata: otaStatus?.flash_layout?.metadata ?? 'Sector 1 @ 0x08004000 (16 KB)',
    active_slot: otaStatus?.flash_layout?.active_slot ?? 'Sector 5 @ 0x08020000 (128 KB)',
    staging_slot: otaStatus?.flash_layout?.staging_slot ?? 'Sector 6 @ 0x08040000 (128 KB)',
    backup_slot: otaStatus?.flash_layout?.backup_slot ?? 'Sector 7 @ 0x08060000 (128 KB)',
  }

  const shaDisplay =
    activeShaPrefix && (mcuOnline || !/^0+$/.test(activeShaPrefix)) ? activeShaPrefix : '—'
  const crcDisplay =
    activeCrcHex && (mcuOnline || activeCrcHex !== '0x00000000') ? activeCrcHex : '—'

  const normalizedUploadVersion = normalizeSemver(uploadVersion)
  const uploadSizeError =
    uploadFile === null
      ? null
      : uploadFile.size < OTA_MIN_BYTES
        ? `Too small (${uploadFile.size} B < ${OTA_MIN_BYTES} B)`
        : uploadFile.size > OTA_MAX_BYTES
          ? `Exceeds 128 KB (${(uploadFile.size / 1024).toFixed(1)} KB)`
          : null

  const applyBlockedByInterlock = autoApply && !safeToApply

  const canDeployRelease =
    canDeploy &&
    !inProgress &&
    plantReachable &&
    selectedRelease !== null &&
    selectedRelease.valid_vector_table &&
    !applyBlockedByInterlock

  const canUploadFlash =
    canDeploy &&
    !inProgress &&
    plantReachable &&
    uploadFile !== null &&
    uploadSizeError === null &&
    normalizedUploadVersion !== null &&
    !applyBlockedByInterlock

  const handleManualRefresh = async () => {
    setRefreshing(true)
    try {
      await onRefreshOta()
    } finally {
      setRefreshing(false)
    }
  }

  const handleFileChange = (file: File | null) => {
    setUploadFile(file)
    if (file && !uploadVersion.trim()) {
      const guessed = extractVersionFromFilename(file.name)
      if (guessed) setUploadVersion(guessed)
    }
  }

  const handleRequestDeployRelease = () => {
    if (!selectedRelease) return
    const targetVer = formatFirmwareVersion(selectedRelease.version)
    const rollbackNote = selectedRelease.is_test_rollback
      ? ' [ROLLBACK TEST IMAGE — omits boot confirm]'
      : ''

    onRequestOtaConfirmation({
      kind: 'OTA',
      equipmentTag: 'MCU-01 / STM32F407VG',
      equipmentName: 'OTA Bootloader',
      actionLabel: autoApply
        ? `FLASH OTA ${targetVer} (APPLY & REBOOT)`
        : `STAGE OTA ${targetVer} (SECTOR 6)`,
      actionValue: `release:${selectedRelease.filename}:${autoApply ? 'apply' : 'stage'}`,
      severity: 'operator',
      description: `${selectedRelease.filename} (${selectedRelease.size_kb.toFixed(2)} KB, SHA ${selectedRelease.sha256_prefix}, CRC ${selectedRelease.crc32_hex}). ${
        autoApply
          ? 'Stage to Sector 6, verify, reboot with 3-attempt Sector 7 rollback.'
          : 'Stage & verify in Sector 6 without reboot.'
      }${rollbackNote}`,
      interlockSummary: autoApply
        ? safeToApply
          ? 'SAFE TO APPLY (P-101 OFF · XV-101 CLOSED)'
          : 'BLOCKED (ACTUATORS ACTIVE)'
        : 'STAGE ONLY (NO REBOOT)',
      onConfirm: async () => {
        try {
          onTriggerFastPoll()
          const res = await flashOtaRelease({
            release_name: selectedRelease.filename,
            confirmed: true,
            apply_now: autoApply,
          })
          onNotify(
            'info',
            `OTA Started (${formatFirmwareVersion(res.version)})`,
            `${res.release_name} (${(res.size_bytes / 1024).toFixed(1)} KB) · Audit #${res.audit_id}`,
          )
          void onRefreshOta()
        } catch (err) {
          onNotify(
            'error',
            'OTA Rejected',
            err instanceof Error ? err.message : 'Failed to initiate OTA release transfer',
          )
        }
      },
    })
  }

  const handleRequestUploadFlash = () => {
    if (!uploadFile || !normalizedUploadVersion) return
    const targetVer = formatFirmwareVersion(normalizedUploadVersion)
    const sizeKb = (uploadFile.size / 1024).toFixed(2)
    const fileToSend = uploadFile
    const verToSend = normalizedUploadVersion

    onRequestOtaConfirmation({
      kind: 'OTA',
      equipmentTag: 'MCU-01 / STM32F407VG',
      equipmentName: 'OTA Bootloader',
      actionLabel: autoApply
        ? `UPLOAD & FLASH ${targetVer} (APPLY & REBOOT)`
        : `UPLOAD & STAGE ${targetVer} (SECTOR 6)`,
      actionValue: `upload:${fileToSend.name}:${verToSend}:${autoApply ? 'apply' : 'stage'}`,
      severity: 'operator',
      description: `${fileToSend.name} (${sizeKb} KB, ${targetVer}). ${
        autoApply
          ? 'Stage to Sector 6, verify, reboot with 3-attempt Sector 7 rollback.'
          : 'Stage & verify in Sector 6 without reboot.'
      }`,
      interlockSummary: autoApply
        ? safeToApply
          ? 'SAFE TO APPLY (P-101 OFF · XV-101 CLOSED)'
          : 'BLOCKED (ACTUATORS ACTIVE)'
        : 'STAGE ONLY (NO REBOOT)',
      onConfirm: async () => {
        try {
          onTriggerFastPoll()
          const res = await uploadOtaFirmware({
            file: fileToSend,
            version: verToSend,
            apply_now: autoApply,
            confirmed: true,
          })
          setUploadFile(null)
          setUploadVersion('')
          if (fileInputRef.current) fileInputRef.current.value = ''
          onNotify(
            'info',
            `Custom OTA Started (${formatFirmwareVersion(res.version)})`,
            `${res.filename} (${(res.size_bytes / 1024).toFixed(1)} KB) · Audit #${res.audit_id}`,
          )
          void onRefreshOta()
        } catch (err) {
          onNotify(
            'error',
            'Custom OTA Rejected',
            err instanceof Error ? err.message : 'Failed to upload firmware binary',
          )
        }
      },
    })
  }

  const handleAbortTransfer = async () => {
    setAborting(true)
    try {
      const res = await abortOtaTransfer()
      onNotify('warning', 'OTA Aborted', `Transfer cancelled · Audit #${res.audit_id}`)
      await onRefreshOta()
    } catch (err) {
      onNotify(
        'error',
        'OTA Abort Failed',
        err instanceof Error ? err.message : 'Unable to abort OTA transfer',
      )
    } finally {
      setAborting(false)
    }
  }

  return (
    <section id="ota-manager-panel" className="panel ota-panel" aria-label="OTA Firmware">
      <div className="panel-header">
        <h3 className="panel-title">OTA FIRMWARE</h3>
        <div className="toolbar-group">
          <span
            id="ota-poll-rate-badge"
            className={`ota-poll-chip mono ${pollingFast ? 'ota-poll-chip--fast' : ''}`}
          >
            {pollingFast ? '4 Hz' : '0.3 Hz'}
          </span>
          <button
            id="btn-ota-refresh"
            type="button"
            className="btn btn-sm"
            onClick={() => void handleManualRefresh()}
            disabled={refreshing}
          >
            {refreshing ? '...' : 'Query'}
          </button>
        </div>
      </div>

      <div className="panel-body ota-body" style={{ gap: 6 }}>
        {/* 1-Line Bootloader Status Console */}
        <div
          className="uart-terminal"
          style={{
            height: 'auto',
            overflow: 'hidden',
            overflowX: 'auto',
            padding: '4px 8px',
            whiteSpace: 'nowrap',
          }}
          aria-label="Bootloader status"
        >
          <span id="ota-active-version" className="uart-line--sys" style={{ fontWeight: 700 }}>
            {formatFirmwareVersion(activeVersion)}
          </span>
          {' | '}
          <span
            id="ota-state-badge"
            style={{
              fontWeight: 700,
              color:
                stateBadge.tone === 'crit'
                  ? '#ff6666'
                  : stateBadge.tone === 'rollback'
                    ? '#ffff66'
                    : stateBadge.tone === 'blue'
                      ? '#66ccff'
                      : '#90ee90',
            }}
          >
            {stateBadge.label}
          </span>
          {' | SHA '}
          <span id="ota-active-sha256">{shaDisplay}</span>
          {' | CRC '}
          <span id="ota-active-crc32">{crcDisplay}</span>
          {' | Attempts '}
          <span
            id="ota-boot-attempts"
            style={{
              color: bootAttempts >= 3 ? '#ff6666' : bootAttempts > 0 ? '#ffff66' : undefined,
            }}
          >
            {bootAttempts}/3
          </span>
          {' | Rollbacks '}
          <span
            id="ota-rollback-count"
            style={{ color: rollbackCount > 0 ? '#ffff66' : undefined }}
          >
            {rollbackCount}
          </span>
          {!plantReachable && otaStatus && (
            <span className="uart-line--warn"> | BRIDGE OFFLINE</span>
          )}
          {plantReachable && !mcuOnline && (
            <span className="uart-line--warn"> | MCU OFFLINE</span>
          )}
        </div>

        {/* Compact 5-Slot Flash Bar */}
        <div className="ota-flash-map" aria-label="STM32F4 Flash Partitions">
          <div className="ota-slot-card ota-slot-card--locked" title={flashLayout.bootloader}>
            <div className="ota-slot-head">
              <span className="ota-slot-title">Boot</span>
              <span className="ota-slot-tag mono">LOCKED</span>
            </div>
            <span className="ota-slot-addr mono">
              {compactSlotAddr(flashLayout.bootloader, '0x08000000 · 16KB')}
            </span>
          </div>

          <div className="ota-slot-card" title={flashLayout.metadata}>
            <div className="ota-slot-head">
              <span className="ota-slot-title">Meta</span>
              <span className="ota-slot-tag mono">CRC32</span>
            </div>
            <span className="ota-slot-addr mono">
              {compactSlotAddr(flashLayout.metadata, '0x08004000 · 16KB')}
            </span>
          </div>

          <div className="ota-slot-card ota-slot-card--active" title={flashLayout.active_slot}>
            <div className="ota-slot-head">
              <span className="ota-slot-title">Active</span>
              <span className="ota-slot-tag ota-slot-tag--active mono">
                {formatFirmwareVersion(activeVersion)}
              </span>
            </div>
            <span className="ota-slot-addr mono">
              {compactSlotAddr(flashLayout.active_slot, '0x08020000 · 128KB')}
            </span>
          </div>

          <div
            className={`ota-slot-card ${
              inProgress ||
              otaState === 'RECEIVING' ||
              otaState === 'READY' ||
              otaState === 'PENDING_INSTALL'
                ? 'ota-slot-card--staging'
                : ''
            }`}
            title={flashLayout.staging_slot}
          >
            <div className="ota-slot-head">
              <span className="ota-slot-title">Staging</span>
              <span
                className={`ota-slot-tag mono ${
                  inProgress || otaState === 'RECEIVING' || otaState === 'PENDING_INSTALL'
                    ? 'ota-slot-tag--blue'
                    : ''
                }`}
              >
                {inProgress
                  ? `${percent.toFixed(0)}%`
                  : otaState === 'READY'
                    ? 'STAGED'
                    : otaState === 'PENDING_INSTALL'
                      ? 'PENDING'
                      : 'IDLE'}
              </span>
            </div>
            <span className="ota-slot-addr mono">
              {compactSlotAddr(flashLayout.staging_slot, '0x08040000 · 128KB')}
            </span>
          </div>

          <div
            className={`ota-slot-card ${
              otaState === 'ROLLED_BACK' || rollbackCount > 0 ? 'ota-slot-card--backup-used' : ''
            }`}
            title={flashLayout.backup_slot}
          >
            <div className="ota-slot-head">
              <span className="ota-slot-title">Backup</span>
              <span
                className={`ota-slot-tag mono ${
                  otaState === 'ROLLED_BACK' ? 'ota-slot-tag--warn' : ''
                }`}
              >
                {otaState === 'ROLLED_BACK' ? 'RESTORED' : 'ARMED'}
              </span>
            </div>
            <span className="ota-slot-addr mono">
              {compactSlotAddr(flashLayout.backup_slot, '0x08060000 · 128KB')}
            </span>
          </div>
        </div>

        {/* Compact 1-Line Safety Gate */}
        <div
          id="ota-safety-interlock"
          className={`ota-interlock-gate ${
            safeToApply ? 'ota-interlock-gate--safe' : 'ota-interlock-gate--blocked'
          }`}
          style={{ padding: '3px 8px' }}
          role="status"
        >
          <div className="ota-interlock-left">
            <span
              className={`ota-interlock-pill mono ${
                safeToApply ? 'ota-interlock-pill--safe' : 'ota-interlock-pill--blocked'
              }`}
            >
              {safeToApply ? 'SAFE TO APPLY' : 'BLOCKED'}
            </span>
            <span className="ota-interlock-meta mono">
              {telemetry
                ? `P-101 ${pumpActive ? 'ON' : 'OFF'} · XV-101 ${valveActive ? 'OPEN' : 'CLOSED'} · ${fsmState}`
                : otaStatus?.safety_reason || 'Awaiting telemetry'}
            </span>
          </div>
          {!canDeploy && (
            <span
              id="ota-rbac-notice"
              className="mono"
              style={{ fontSize: 10.5, fontWeight: 700, color: 'var(--isa-amber)' }}
            >
              VIEWER (READ-ONLY)
            </span>
          )}
        </div>

        {otaState === 'ROLLED_BACK' && (
          <div
            id="ota-rollback-alert"
            className="faceplate-notice faceplate-notice--crit mono"
            style={{ padding: '3px 7px' }}
          >
            ROLLBACK: Restored {formatFirmwareVersion(activeVersion)} from Sector 7 (count:{' '}
            {rollbackCount})
          </div>
        )}

        {/* Live Transfer Progress & Pipeline (only when active or recently run) */}
        {showTransferPanel && (
          <div
            id="ota-transfer-progress"
            className={`ota-progress-box ${
              inProgress
                ? 'ota-progress-box--active'
                : phase.toUpperCase() === 'FAILED'
                  ? 'ota-progress-box--error'
                  : phase.toUpperCase() === 'ABORTED' || otaState === 'ROLLED_BACK'
                    ? 'ota-progress-box--warn'
                    : ''
            }`}
            style={{ padding: '6px 8px' }}
          >
            <div className="ota-progress-head">
              <div className="toolbar-group">
                <span
                  id="ota-phase-badge"
                  className={`ota-phase-badge ota-phase-badge--${phaseDisplay.tone} mono`}
                >
                  {phaseDisplay.label}
                </span>
                {otaStatus?.target_version && (
                  <span className="threshold-chip">
                    {formatFirmwareVersion(activeVersion)} →{' '}
                    {formatFirmwareVersion(otaStatus.target_version)}
                  </span>
                )}
              </div>

              {inProgress && (
                <button
                  id="btn-ota-abort"
                  type="button"
                  className="btn btn-sm btn-danger"
                  disabled={!canDeploy || aborting}
                  onClick={() => void handleAbortTransfer()}
                >
                  {aborting ? '...' : 'Abort'}
                </button>
              )}
            </div>

            <div className="ota-pipeline" aria-label="OTA Transfer Phases">
              {PIPELINE_STEPS.map((step, idx) => {
                const status = getPipelineStepStatus(idx, phase, otaState, percent)
                return (
                  <div
                    key={step.key}
                    className={`ota-pipeline-step ota-pipeline-step--${status} mono`}
                  >
                    <span className="ota-pipeline-num">{idx + 1}</span>
                    <span>{step.label}</span>
                  </div>
                )
              })}
            </div>

            <div className="bar-row" style={{ marginBottom: 0 }}>
              <div className="bar-row-head mono" style={{ fontSize: 11 }}>
                <span>
                  {(bytesSent / 1024).toFixed(1)}/{(totalBytes / 1024).toFixed(1)} KB ({chunksSent}/
                  {totalChunks} ch) · Retries:{' '}
                  <strong
                    id="ota-chunk-retries"
                    style={{ color: retries > 0 ? 'var(--isa-amber)' : undefined }}
                  >
                    {retries}
                  </strong>{' '}
                  · <span id="ota-elapsed-s">{elapsedS.toFixed(1)}s</span>
                  {rebootTransitionS !== null ? ` · Swap ${rebootTransitionS.toFixed(2)}s` : ''}
                </span>
                <strong id="ota-progress-pct">{percent.toFixed(1)}%</strong>
              </div>
              <div className="bar-track" style={{ height: 13 }}>
                <div
                  id="ota-progress-bar-fill"
                  className={`bar-fill ${
                    phase.toUpperCase() === 'FAILED'
                      ? 'bar-fill--crit'
                      : phase.toUpperCase() === 'ABORTED' || otaState === 'ROLLED_BACK'
                        ? 'bar-fill--warn'
                        : inProgress
                          ? 'bar-fill--blue'
                          : ''
                  }`}
                  style={{ width: `${Math.max(inProgress ? 2 : 0, percent)}%` }}
                />
              </div>
            </div>

            {otaStatus?.error && (
              <div
                id="ota-transfer-error"
                className="faceplate-notice faceplate-notice--crit mono"
                style={{ padding: '3px 7px' }}
              >
                ERR: {otaStatus.error}
              </div>
            )}
          </div>
        )}

        {/* Release Radio List + Compact Action Bar */}
        <div id="ota-mode-releases" style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
          {releases.length === 0 ? (
            <div className="faceplate-notice mono" style={{ padding: '4px 7px' }}>
              No firmware images in firmware/build/releases/.
            </div>
          ) : (
            <div
              className="ota-release-list"
              role="radiogroup"
              aria-label="Firmware releases"
            >
              {releases.map((rel) => {
                const isSelected = selectedRelease?.filename === rel.filename
                const isRunning = activeVersion === rel.version && !rel.is_test_rollback
                return (
                  <label
                    key={rel.filename}
                    className={`ota-release-row ${
                      isSelected ? 'ota-release-row--selected' : ''
                    } ${!rel.valid_vector_table ? 'ota-release-row--invalid' : ''}`}
                    style={{ padding: '4px 7px', alignItems: 'center' }}
                  >
                    <input
                      type="radio"
                      name="ota-prebuilt-release"
                      value={rel.filename}
                      checked={isSelected}
                      disabled={!canDeploy || inProgress}
                      onChange={() => setUserSelectedRelease(rel.filename)}
                      style={{ marginTop: 0 }}
                    />
                    <div
                      style={{
                        flex: 1,
                        minWidth: 0,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div className="ota-release-tags">
                        <span className="mono ota-release-name">{rel.filename}</span>
                        <span className="ota-ver-chip mono">
                          {formatFirmwareVersion(rel.version)}
                        </span>
                        {isRunning && <span className="ota-tag-running mono">RUNNING</span>}
                        {rel.is_test_rollback && (
                          <span className="ota-tag-rollback mono">ROLLBACK TEST</span>
                        )}
                        {!rel.valid_vector_table && (
                          <span className="ota-tag-invalid mono">INVALID</span>
                        )}
                      </div>
                      <span className="ota-release-meta mono">
                        {rel.size_kb.toFixed(1)} KB · SHA {rel.sha256_prefix} · {rel.crc32_hex}
                      </span>
                    </div>
                  </label>
                )
              })}
            </div>
          )}

          {/* Action Row: Auto-Apply + Custom .bin Toggle + FLASH */}
          <div className="ota-apply-bar" style={{ padding: '4px 7px' }}>
            <div className="toolbar-group" style={{ gap: 8 }}>
              <label className="ota-checkbox-label">
                <input
                  id="chk-ota-auto-apply"
                  type="checkbox"
                  checked={autoApply}
                  disabled={!canDeploy || inProgress}
                  onChange={(e) => setAutoApply(e.target.checked)}
                />
                <strong>Auto-Apply</strong>
              </label>
              <span
                className={`mono ota-apply-mode-tag ${
                  applyBlockedByInterlock ? 'ota-apply-mode-tag--warn' : ''
                }`}
              >
                {!autoApply
                  ? 'Stage S6 only'
                  : applyBlockedByInterlock
                    ? 'Stop actuators or uncheck to stage'
                    : 'Apply & reboot'}
              </span>
            </div>

            <div className="toolbar-group">
              <button
                id="btn-ota-custom-toggle"
                type="button"
                className={`btn btn-sm ${customOpen ? 'btn-outline-blue' : ''}`}
                aria-expanded={customOpen}
                onClick={() => setCustomOpen((prev) => !prev)}
              >
                {customOpen ? 'Custom .bin ▾' : 'Custom .bin ▸'}
              </button>
              <button
                id="btn-ota-deploy-release"
                type="button"
                className="btn btn-sm btn-primary"
                disabled={!canDeployRelease}
                onClick={handleRequestDeployRelease}
              >
                {autoApply ? 'FLASH' : 'STAGE'}
              </button>
            </div>
          </div>

          {/* Collapsible Mode 2: Custom .bin Upload (hidden by default) */}
          {customOpen && (
            <div
              id="ota-mode-upload"
              style={{
                padding: '6px 7px',
                border: '1px solid #000000',
                backgroundColor: '#e8e5dd',
                display: 'flex',
                flexDirection: 'column',
                gap: 5,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <input
                  ref={fileInputRef}
                  id="input-ota-file"
                  type="file"
                  accept=".bin,application/octet-stream"
                  className="ota-file-input"
                  style={{ flex: 1, minWidth: 180, padding: '2px 5px' }}
                  disabled={!canDeploy || inProgress}
                  onChange={(e) => handleFileChange(e.target.files?.[0] ?? null)}
                />
                <input
                  id="input-ota-version"
                  type="text"
                  className="field-input"
                  style={{ width: 92 }}
                  placeholder="v1.2.0"
                  aria-label="Firmware SemVer"
                  value={uploadVersion}
                  disabled={!canDeploy || inProgress}
                  onChange={(e) => setUploadVersion(e.target.value)}
                />
                <button
                  id="btn-ota-upload-flash"
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={!canUploadFlash}
                  onClick={handleRequestUploadFlash}
                >
                  {autoApply ? 'UPLOAD & FLASH' : 'UPLOAD & STAGE'}
                </button>
              </div>

              {(uploadSizeError || (uploadVersion.trim() !== '' && normalizedUploadVersion === null)) && (
                <div className="ota-field-error mono">
                  {uploadSizeError ?? 'Invalid SemVer (use X.Y.Z, 0-255)'}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </section>
  )
}
