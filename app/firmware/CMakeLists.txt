cmake_minimum_required(VERSION 3.16)

if(NOT WISPY_ROLE MATCHES "^(transmitter|receiver)$")
    message(FATAL_ERROR "Set WISPY_ROLE to transmitter or receiver")
endif()
set(PROJECT_VER "1.0.0")
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(wispy_${WISPY_ROLE})
