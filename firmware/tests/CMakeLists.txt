cmake_minimum_required(VERSION 3.16)
project(tank_firmware_host_tests C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

enable_testing()

add_executable(test_firmware
    test_firmware.c
    ../src/protocol.c
    ../src/sensor_filter.c
    ../src/tank_fsm.c
    ../src/sha256.c
    ../src/stm32f4_flash.c
    ../src/ota_manager.c
    ../bootloader/main.c
)

target_include_directories(test_firmware PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/../include"
    "${CMAKE_CURRENT_SOURCE_DIR}/../bootloader"
)

target_compile_definitions(test_firmware PRIVATE
    HOST_TEST=1
)

target_compile_options(test_firmware PRIVATE
    -O2
    -g
    -Wall
    -Wextra
    -Werror
    -Wshadow
    -Wdouble-promotion
    -Wno-unused-parameter
)

target_link_libraries(test_firmware PRIVATE m)

add_test(NAME test_firmware COMMAND test_firmware)
