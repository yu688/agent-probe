cmake_minimum_required(VERSION 3.22)

set(IDF_TARGET "esp32c3" CACHE STRING "ESP32 USB-UART bridge target")
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
idf_build_set_property(MINIMAL_BUILD ON)
project(agent_esp32_coprocessor)

if(NOT IDF_TARGET STREQUAL "esp32c3")
    message(FATAL_ERROR "USB-UART bridge requires IDF_TARGET=esp32c3; use a fresh build directory and sdkconfig")
endif()
