"""Headless Renode process manager and TCP Monitor client for STM32F4 SIL.

Provides:
- RenodeMonitorClient: Async TCP client for Renode Monitor (`--port`), handling
  telnet IAC stripping, ANSI cleanup, command execution, and GPIO Port D queries
  (both named peripheral `.State` and direct STM32F4 GPIOD->ODR register reads).
- RenodeProcess: Async subprocess manager for `/home/antigravity/tools/renode/renode`
  with custom UART port, monitor port, `.resc` script, and clean teardown.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

DEFAULT_RENODE_BIN = "/home/antigravity/tools/renode/renode"
DEFAULT_RESC_PATH = "/home/antigravity/industrial-tank-scada/renode/tank_sil.resc"

# STM32F407VG GPIO Port D (base 0x40020C00) Output Data Register (offset 0x14)
STM32F4_GPIOD_BASE = 0x40020C00
STM32F4_GPIOD_ODR_ADDR = STM32F4_GPIOD_BASE + 0x14

PD12_PUMP_RELAY_BIT = 12
PD13_VALVE_SOLENOID_BIT = 13
PD14_FAULT_LED_BIT = 14
PD15_HEARTBEAT_LED_BIT = 15

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PROMPT_RE = re.compile(r"\([A-Za-z0-9_.\-/: ]+\)\s*$")
_LEADING_PROMPT_RE = re.compile(r"^(?:\([A-Za-z0-9_.\-/: ]+\)\s*)+")
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")


def strip_telnet_iac(data: bytes) -> bytes:
    """Remove telnet IAC (0xFF) command and subnegotiation sequences from raw TCP stream."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0xFF:  # IAC
            if i + 1 >= n:
                break
            cmd = data[i + 1]
            if cmd == 0xFF:  # Escaped literal 0xFF
                out.append(0xFF)
                i += 2
            elif cmd in (0xFB, 0xFC, 0xFD, 0xFE):  # WILL, WONT, DO, DONT + 1 option byte
                i += 3
            elif cmd == 0xFA:  # SB ... IAC SE
                i += 2
                while i < n - 1:
                    if data[i] == 0xFF and data[i + 1] == 0xF0:
                        i += 2
                        break
                    i += 1
                else:
                    i = n
            else:
                i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def clean_monitor_text(raw: bytes) -> str:
    """Strip telnet IAC bytes, ANSI escape sequences, and normalize line endings."""
    text = strip_telnet_iac(raw).decode("utf-8", errors="replace")
    text = _ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


class RenodeMonitorError(RuntimeError):
    """Raised when a Renode Monitor TCP operation fails."""


class RenodeMonitorClient:
    """Async TCP client for Renode's Monitor socket (`--port`)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 1234,
        default_timeout_s: float = 3.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.default_timeout_s = float(default_timeout_s)
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self, timeout_s: Optional[float] = None) -> None:
        """Establish TCP connection to Renode Monitor and drain initial banner/prompt."""
        timeout = self.default_timeout_s if timeout_s is None else timeout_s
        await self.close()
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=timeout,
        )
        # Drain initial monitor banner up to first prompt (best effort)
        try:
            await self._read_until_prompt(timeout_s=min(timeout, 1.5))
        except asyncio.TimeoutError:
            pass

    async def close(self) -> None:
        """Close the Monitor TCP connection."""
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _drain_buffered(self, idle_timeout_s: float = 0.002) -> bytes:
        """Discard any unsolicited bytes already queued in the monitor TCP stream."""
        if self._reader is None:
            return b""
        drained = bytearray()
        await asyncio.sleep(0)
        while True:
            try:
                chunk = await asyncio.wait_for(
                    self._reader.read(4096),
                    timeout=idle_timeout_s,
                )
            except asyncio.TimeoutError:
                break
            if not chunk:
                raise RenodeMonitorError("Renode Monitor closed TCP connection")
            drained.extend(chunk)
        return bytes(drained)

    async def _read_until_prompt(self, timeout_s: float) -> str:
        if self._reader is None:
            raise RenodeMonitorError("Renode Monitor client is not connected")

        buf = bytearray()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"Timed out waiting for Renode Monitor prompt (received: {clean_monitor_text(bytes(buf))!r})"
                )
            chunk = await asyncio.wait_for(self._reader.read(4096), timeout=remaining)
            if not chunk:
                raise RenodeMonitorError("Renode Monitor closed TCP connection")
            buf.extend(chunk)
            text = clean_monitor_text(bytes(buf))
            lines = text.split("\n")
            if lines and _PROMPT_RE.search(lines[-1]):
                return text

    async def sync(
        self,
        sentinel: str = "__RENODE_READY__",
        timeout_s: Optional[float] = None,
    ) -> str:
        """Synchronize the monitor stream using an `echo <sentinel>` barrier.

        Drains any prior unsolicited startup output or extra prompts and returns
        the active prompt text once `<sentinel>` output followed by a fresh
        monitor prompt has been observed.
        """
        timeout = self.default_timeout_s if timeout_s is None else timeout_s
        async with self._lock:
            if not self.connected:
                await self.connect(timeout_s=timeout)
            assert self._writer is not None and self._reader is not None

            await self._drain_buffered(idle_timeout_s=0.01)

            self._writer.write(f'echo "{sentinel}"\n'.encode("utf-8"))
            await asyncio.wait_for(self._writer.drain(), timeout=timeout)

            buf = bytearray()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout

            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError(
                        f"Timed out waiting for Renode Monitor sync sentinel {sentinel!r} "
                        f"(received: {clean_monitor_text(bytes(buf))!r})"
                    )
                chunk = await asyncio.wait_for(self._reader.read(4096), timeout=remaining)
                if not chunk:
                    raise RenodeMonitorError("Renode Monitor closed TCP connection during sync")
                buf.extend(chunk)
                text = clean_monitor_text(bytes(buf))
                lines = text.split("\n")
                if not lines or not _PROMPT_RE.search(lines[-1]):
                    continue
                if any(
                    _LEADING_PROMPT_RE.sub("", line).strip() == sentinel
                    for line in lines[:-1]
                ):
                    return lines[-1].strip()

    async def execute(self, command: str, timeout_s: Optional[float] = None) -> str:
        """Execute a Renode Monitor command and return its cleaned text output."""
        timeout = self.default_timeout_s if timeout_s is None else timeout_s
        async with self._lock:
            if not self.connected:
                await self.connect(timeout_s=timeout)
            assert self._writer is not None

            # Flush any stray unsolicited prompt/output that arrived while idle
            await self._drain_buffered(idle_timeout_s=0.002)

            cmd_clean = command.strip()
            self._writer.write((cmd_clean + "\n").encode("utf-8"))
            await asyncio.wait_for(self._writer.drain(), timeout=timeout)

            raw_response = await self._read_until_prompt(timeout_s=timeout)
            lines = raw_response.split("\n")

            # Remove trailing prompt line
            if lines and _PROMPT_RE.search(lines[-1]):
                lines.pop()

            # Remove echoed command line if present (even if preceded by a prompt)
            if lines:
                first_stripped = _LEADING_PROMPT_RE.sub("", lines[0]).strip()
                if first_stripped == cmd_clean:
                    lines.pop(0)

            return "\n".join(line.rstrip() for line in lines).strip()

    async def query_peripheral_state(
        self,
        peripheral_path: str = "sysbus.gpioPortD.PumpRelay",
        timeout_s: Optional[float] = None,
    ) -> Optional[bool]:
        """Query `<peripheral_path> State` on Renode Monitor.

        Returns True/False if the peripheral responds with a boolean state,
        or None if the peripheral path does not exist or returned an error.
        """
        resp = await self.execute(f"{peripheral_path} State", timeout_s=timeout_s)
        low = resp.lower()
        if "error" in low or "no such" in low or "could not" in low or "invalid" in low:
            return None
        for token in reversed(resp.split()):
            t = token.strip().lower()
            if t == "true":
                return True
            if t == "false":
                return False
        return None

    async def read_double_word(self, address: int, timeout_s: Optional[float] = None) -> int:
        """Read a 32-bit word from sysbus at `address` via Renode Monitor."""
        resp = await self.execute(f"sysbus ReadDoubleWord 0x{address:08X}", timeout_s=timeout_s)
        match = _HEX_RE.search(resp)
        if not match:
            raise RenodeMonitorError(
                f"Failed to parse uint32 from sysbus ReadDoubleWord 0x{address:08X}: {resp!r}"
            )
        return int(match.group(0), 16)

    async def read_gpio_port_d_odr(self, timeout_s: Optional[float] = None) -> int:
        """Read STM32F4 GPIOD->ODR register (0x40020C14)."""
        return await self.read_double_word(STM32F4_GPIOD_ODR_ADDR, timeout_s=timeout_s)

    async def get_gpio_port_d_pins(self, timeout_s: Optional[float] = None) -> dict[str, Any]:
        """Return hardware pin states for PD12..PD15 from STM32F4 GPIOD->ODR."""
        odr = await self.read_gpio_port_d_odr(timeout_s=timeout_s)
        return {
            "pump_relay": bool(odr & (1 << PD12_PUMP_RELAY_BIT)),
            "valve_solenoid": bool(odr & (1 << PD13_VALVE_SOLENOID_BIT)),
            "fault_led": bool(odr & (1 << PD14_FAULT_LED_BIT)),
            "heartbeat_led": bool(odr & (1 << PD15_HEARTBEAT_LED_BIT)),
            "odr_raw": odr,
        }

    async def get_pump_relay_state(
        self,
        peripheral_path: str = "sysbus.gpioPortD.PumpRelay",
        timeout_s: Optional[float] = None,
    ) -> bool:
        """Return PD12 PumpRelay hardware state.

        Tries `<peripheral_path> State` first, then falls back to STM32F4 GPIOD->ODR bit 12.
        """
        state = await self.query_peripheral_state(peripheral_path, timeout_s=timeout_s)
        if state is not None:
            return state
        pins = await self.get_gpio_port_d_pins(timeout_s=timeout_s)
        return bool(pins["pump_relay"])


class RenodeProcess:
    """Headless Renode subprocess manager with integrated Monitor client."""

    def __init__(
        self,
        *,
        resc_path: Optional[str | Path] = DEFAULT_RESC_PATH,
        uart_port: int = 3456,
        monitor_port: int = 1234,
        renode_bin: str | Path = DEFAULT_RENODE_BIN,
        elf_path: Optional[str | Path] = None,
        extra_commands: Sequence[str] = (),
        startup_timeout_s: float = 20.0,
        hide_log: bool = True,
        cwd: Optional[str | Path] = None,
    ) -> None:
        self.renode_bin = str(renode_bin)
        self.resc_path = str(resc_path) if resc_path is not None else None
        self.uart_port = int(uart_port)
        self.monitor_port = int(monitor_port)
        self.elf_path = str(elf_path) if elf_path is not None else None
        self.extra_commands = list(extra_commands)
        self.startup_timeout_s = float(startup_timeout_s)
        self.hide_log = bool(hide_log)
        self.cwd = str(cwd) if cwd is not None else None

        self.process: Optional[asyncio.subprocess.Process] = None
        self.monitor = RenodeMonitorClient(host="127.0.0.1", port=self.monitor_port)

    @property
    def is_running(self) -> bool:
        return self.process is not None and self.process.returncode is None

    def build_command_line(self) -> list[str]:
        """Construct headless Renode CLI invocation with custom UART & monitor ports."""
        cmd = [
            self.renode_bin,
            "--disable-gui",
            "--plain",
            "--port",
            str(self.monitor_port),
        ]
        if self.hide_log:
            cmd.append("--hide-log")

        init_stmts: list[str] = [f"$uart_port={self.uart_port}"]
        if self.elf_path:
            init_stmts.append(f"$bin=@{self.elf_path}")
        if self.resc_path:
            init_stmts.append(f"include @{self.resc_path}")
        init_stmts.extend(self.extra_commands)
        # Set completion flag after all startup scripts and commands finish executing
        init_stmts.append("$__renode_init_done=1")

        if init_stmts:
            cmd.extend(["-e", "; ".join(init_stmts)])
        return cmd

    async def start(self) -> None:
        """Spawn headless Renode, wait for Monitor + `.resc` completion, and align prompts."""
        if self.is_running:
            return

        if not os.path.exists(self.renode_bin):
            raise FileNotFoundError(f"Renode binary not found at {self.renode_bin}")

        cmd = self.build_command_line()
        logger.info("Starting headless Renode: %s", " ".join(cmd))

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
        )

        # Wait until Renode Monitor port accepts connections AND startup `-e` script finishes
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.startup_timeout_s
        last_err: Optional[Exception] = None
        attempt = 0

        while loop.time() < deadline:
            if self.process.returncode is not None:
                stderr_out = ""
                if self.process.stderr is not None:
                    stderr_bytes = await self.process.stderr.read()
                    stderr_out = stderr_bytes.decode("utf-8", errors="replace").strip()
                raise RenodeMonitorError(
                    f"Renode exited prematurely with code {self.process.returncode}: {stderr_out}"
                )

            remaining = max(0.5, deadline - loop.time())
            try:
                if not self.monitor.connected:
                    await self.monitor.connect(timeout_s=min(1.0, remaining))

                attempt += 1
                sentinel = f"__RENODE_READY_{attempt}__"
                prompt = await self.monitor.sync(
                    sentinel=sentinel,
                    timeout_s=min(3.0, remaining),
                )

                # Confirm startup `-e` commands (including `.resc`) have finished running
                init_val = await self.monitor.execute(
                    "echo $__renode_init_done",
                    timeout_s=min(2.0, remaining),
                )
                if init_val.strip() != "1":
                    await asyncio.sleep(0.15)
                    continue

                # If a `.resc` script was loaded, confirm a machine is selected & ready
                if self.resc_path:
                    mach_out = await self.monitor.execute(
                        "mach",
                        timeout_s=min(2.0, remaining),
                    )
                    if "no machine selected" in mach_out.lower():
                        await asyncio.sleep(0.15)
                        continue

                logger.info(
                    "Connected and synchronized with Renode Monitor on 127.0.0.1:%d (prompt=%s)",
                    self.monitor_port,
                    prompt,
                )
                return
            except Exception as exc:
                last_err = exc
                await self.monitor.close()
                await asyncio.sleep(0.2)

        await self.stop()
        raise TimeoutError(
            f"Renode Monitor did not become ready on port {self.monitor_port} "
            f"within {self.startup_timeout_s:.1f}s (last error: {last_err})"
        )

    async def execute(self, command: str, timeout_s: Optional[float] = None) -> str:
        """Send a command to Renode Monitor."""
        return await self.monitor.execute(command, timeout_s=timeout_s)

    async def query_peripheral_state(
        self,
        peripheral_path: str = "sysbus.gpioPortD.PumpRelay",
        timeout_s: Optional[float] = None,
    ) -> Optional[bool]:
        """Query a Renode peripheral's State property (e.g., sysbus.gpioPortD.PumpRelay)."""
        return await self.monitor.query_peripheral_state(peripheral_path, timeout_s=timeout_s)

    async def get_gpio_port_d_pins(self, timeout_s: Optional[float] = None) -> dict[str, Any]:
        """Read PD12..PD15 states from STM32F4 GPIOD->ODR."""
        return await self.monitor.get_gpio_port_d_pins(timeout_s=timeout_s)

    async def get_pump_relay_state(
        self,
        peripheral_path: str = "sysbus.gpioPortD.PumpRelay",
        timeout_s: Optional[float] = None,
    ) -> bool:
        """Query PD12 PUMP_RELAY state via Renode Monitor."""
        return await self.monitor.get_pump_relay_state(peripheral_path, timeout_s=timeout_s)

    async def stop(self) -> None:
        """Gracefully stop Renode Monitor connection and terminate subprocess."""
        if self.monitor.connected:
            try:
                assert self.monitor._writer is not None
                self.monitor._writer.write(b"quit\n")
                await asyncio.wait_for(self.monitor._writer.drain(), timeout=0.5)
            except Exception:
                pass
        await self.monitor.close()

        proc = self.process
        self.process = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                logger.warning("Renode did not exit on SIGTERM; sending SIGKILL")
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass

    async def __aenter__(self) -> "RenodeProcess":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()
