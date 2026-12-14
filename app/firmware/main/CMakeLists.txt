idf_component_register(SRCS "main.c" INCLUDE_DIRS "."
    PRIV_REQUIRES esp_event esp_netif esp_timer esp_wifi lwip nvs_flash)
if(WISPY_ROLE STREQUAL "receiver")
    target_compile_definitions(${COMPONENT_LIB} PRIVATE WISPY_RECEIVER=1)
endif()
