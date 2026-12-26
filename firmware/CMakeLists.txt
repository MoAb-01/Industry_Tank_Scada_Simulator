cmake_minimum_required(VERSION 3.16)

if(NOT DEFINED CMAKE_TOOLCHAIN_FILE)
    set(CMAKE_TOOLCHAIN_FILE "${CMAKE_CURRENT_SOURCE_DIR}/cmake/arm-none-eabi.cmake"
        CACHE FILEPATH "ARM Cortex-M4F toolchain file")
endif()

project(tank_controller C ASM)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

set(FREERTOS_DIR "${CMAKE_CURRENT_SOURCE_DIR}/third_party/FreeRTOS-Kernel")
set(BOOT_LINKER_SCRIPT "${CMAKE_CURRENT_SOURCE_DIR}/linker/stm32f407vg_boot.ld")
set(APP_LINKER_SCRIPT  "${CMAKE_CURRENT_SOURCE_DIR}/linker/stm32f407vg_app.ld")

set(FW_OPT_LEVEL    "-O2" CACHE STRING "Application firmware optimization level (-O2 or -O3)")
set(FW_VERSION_MAJOR 1    CACHE STRING "Firmware semantic version MAJOR (0..255)")
set(FW_VERSION_MINOR 0    CACHE STRING "Firmware semantic version MINOR (0..255)")
set(FW_VERSION_PATCH 0    CACHE STRING "Firmware semantic version PATCH (0..255)")

set(RELEASES_DIR "${CMAKE_BINARY_DIR}/releases")

set(FREERTOS_SOURCES
    "${FREERTOS_DIR}/list.c"
    "${FREERTOS_DIR}/queue.c"
    "${FREERTOS_DIR}/tasks.c"
    "${FREERTOS_DIR}/portable/GCC/ARM_CM4F/port.c"
    "${FREERTOS_DIR}/portable/MemMang/heap_4.c"
)

set(APP_SOURCES
    startup/startup_stm32f407xx.s
    src/syscalls.c
    src/hal_board.c
    src/protocol.c
    src/sensor_filter.c
    src/tank_fsm.c
    src/sha256.c
    src/stm32f4_flash.c
    src/ota_manager.c
    src/main.c
)

set(COMMON_WARN_FLAGS
    -g3
    -Wall
    -Wextra
    -Werror
    -Wshadow
    -Wdouble-promotion
    -Wno-unused-parameter
)

# =========================================================================
# 1. Immutable Sector 0 Bootloader (0x08000000, 16 KB)
# =========================================================================
add_executable(bootloader.elf
    bootloader/startup_boot.s
    bootloader/main.c
    src/stm32f4_flash.c
    src/sha256.c
)

target_include_directories(bootloader.elf PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/include"
    "${CMAKE_CURRENT_SOURCE_DIR}/bootloader"
)

target_compile_options(bootloader.elf PRIVATE
    -Os
    ${COMMON_WARN_FLAGS}
)

target_link_options(bootloader.elf PRIVATE
    -Os
    -nostartfiles
    "-Wl,-u,bootloader_main"
    "-T${BOOT_LINKER_SCRIPT}"
    "-Wl,-Map=${CMAKE_BINARY_DIR}/bootloader.map"
    "-Wl,--print-memory-usage"
)

add_custom_command(TARGET bootloader.elf POST_BUILD
    COMMAND "${CMAKE_OBJCOPY}" -O binary
            "$<TARGET_FILE:bootloader.elf>"
            "${CMAKE_BINARY_DIR}/bootloader.bin"
    COMMENT "Generating bootloader.bin (Sector 0 @ 0x08000000)"
)

# =========================================================================
# Helper to define Active-Slot (0x08020000) Tank Controller Application ELF
# =========================================================================
function(add_tank_app_target target_name ver_maj ver_min ver_patch)
    add_executable(${target_name}
        ${APP_SOURCES}
        ${FREERTOS_SOURCES}
    )

    target_include_directories(${target_name} PRIVATE
        "${CMAKE_CURRENT_SOURCE_DIR}/include"
        "${FREERTOS_DIR}/include"
        "${FREERTOS_DIR}/portable/GCC/ARM_CM4F"
    )

    target_compile_definitions(${target_name} PRIVATE
        FW_VERSION_MAJOR=${ver_maj}U
        FW_VERSION_MINOR=${ver_min}U
        FW_VERSION_PATCH=${ver_patch}U
    )

    target_compile_options(${target_name} PRIVATE
        ${FW_OPT_LEVEL}
        ${COMMON_WARN_FLAGS}
    )

    target_link_options(${target_name} PRIVATE
        ${FW_OPT_LEVEL}
        "-T${APP_LINKER_SCRIPT}"
        "-Wl,-Map=${CMAKE_BINARY_DIR}/${target_name}.map"
        "-Wl,--print-memory-usage"
    )

    target_link_libraries(${target_name} PRIVATE m)
endfunction()

# =========================================================================
# 2. Primary Active-Slot Application (default v1.0.0 @ 0x08020000)
# =========================================================================
add_tank_app_target(tank_controller.elf
    ${FW_VERSION_MAJOR} ${FW_VERSION_MINOR} ${FW_VERSION_PATCH}
)

add_custom_command(TARGET tank_controller.elf POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${RELEASES_DIR}"
    COMMAND "${CMAKE_OBJCOPY}" -O binary
            "$<TARGET_FILE:tank_controller.elf>"
            "${CMAKE_BINARY_DIR}/tank_controller.bin"
    COMMAND "${CMAKE_COMMAND}" -E copy
            "${CMAKE_BINARY_DIR}/tank_controller.bin"
            "${RELEASES_DIR}/tank_controller_v${FW_VERSION_MAJOR}.${FW_VERSION_MINOR}.${FW_VERSION_PATCH}.bin"
    COMMAND python3 "${CMAKE_CURRENT_SOURCE_DIR}/scripts/gen_footprint.py"
            "$<TARGET_FILE:tank_controller.elf>"
            "${CMAKE_BINARY_DIR}/footprint.json"
    COMMENT "Generating tank_controller.bin, release v${FW_VERSION_MAJOR}.${FW_VERSION_MINOR}.${FW_VERSION_PATCH}, and footprint.json"
)

# Ensure v1.0.0 release exists even if primary target was configured to a different version
if(NOT ("${FW_VERSION_MAJOR}.${FW_VERSION_MINOR}.${FW_VERSION_PATCH}" STREQUAL "1.0.0"))
    add_tank_app_target(tank_controller_v1.0.0.elf 1 0 0)
    add_custom_command(TARGET tank_controller_v1.0.0.elf POST_BUILD
        COMMAND "${CMAKE_COMMAND}" -E make_directory "${RELEASES_DIR}"
        COMMAND "${CMAKE_OBJCOPY}" -O binary
                "$<TARGET_FILE:tank_controller_v1.0.0.elf>"
                "${RELEASES_DIR}/tank_controller_v1.0.0.bin"
        COMMENT "Generating releases/tank_controller_v1.0.0.bin"
    )
endif()

# =========================================================================
# 3. Release v1.1.0 STM32F4 Binary (for Live Wireless OTA Upgrade Demo/Test)
# =========================================================================
add_tank_app_target(tank_controller_v1.1.0.elf 1 1 0)

add_custom_command(TARGET tank_controller_v1.1.0.elf POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${RELEASES_DIR}"
    COMMAND "${CMAKE_OBJCOPY}" -O binary
            "$<TARGET_FILE:tank_controller_v1.1.0.elf>"
            "${RELEASES_DIR}/tank_controller_v1.1.0.bin"
    COMMENT "Generating releases/tank_controller_v1.1.0.bin"
)

# =========================================================================
# 4. Intentional Unconfirmed Bad-Image Binary (proves 3-attempt Rollback)
# =========================================================================
add_executable(tank_controller_bad_rollback.elf
    startup/startup_stm32f407xx.s
    src/syscalls.c
    src/main.c
)

target_include_directories(tank_controller_bad_rollback.elf PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/include"
)

target_compile_definitions(tank_controller_bad_rollback.elf PRIVATE
    FW_BAD_ROLLBACK_TEST=1
)

target_compile_options(tank_controller_bad_rollback.elf PRIVATE
    -Os
    ${COMMON_WARN_FLAGS}
)

target_link_options(tank_controller_bad_rollback.elf PRIVATE
    -Os
    "-T${APP_LINKER_SCRIPT}"
    "-Wl,-Map=${CMAKE_BINARY_DIR}/tank_controller_bad_rollback.map"
    "-Wl,--print-memory-usage"
)

add_custom_command(TARGET tank_controller_bad_rollback.elf POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${RELEASES_DIR}"
    COMMAND "${CMAKE_OBJCOPY}" -O binary
            "$<TARGET_FILE:tank_controller_bad_rollback.elf>"
            "${RELEASES_DIR}/tank_controller_bad_rollback.bin"
    COMMENT "Generating releases/tank_controller_bad_rollback.bin"
)
