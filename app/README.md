# WiSpy Capture Station

Capture Station controls a pair of original ESP32 boards over USB serial, records labeled CSI, and trains activity models on saved captures. The dashboard listens on the local loopback interface. The bundled firmware targets **ESP32** boards such as an ESP32-WROOM-32 development board. ESP32-C3, ESP32-S3, and other chips require their own firmware port.

## Launch the dashboard

Run these commands from the repository root on Windows with Python 3.11 or later.

```powershell
python -m venv app/.venv
.\app\.venv\Scripts\python.exe -m pip install -r app/requirements.txt
.\app\.venv\Scripts\python.exe app/server.py
```

Open [the local dashboard](http://127.0.0.1:8765). On macOS or Linux, use `app/.venv/bin/python` for the last two commands. To try the interface without a board, add `--demo` to the server command and open the `DEMO` serial monitor. Demo captures and models go to `app/workspace/demo/` and are kept separate from hardware captures.

## Flash and connect the two boards

1. Plug in a board using a USB data cable. Select the new port in **Devices**. To distinguish two identical USB bridges, plug them in one at a time.
2. Select **Receiver**, flash the selected board, and wait for the log to report completion. Flash the other board as **Transmitter**. Close any external serial monitor before flashing or opening the same port in WiSpy. If the upload stalls at connection, follow the board-specific bootloader instructions. [Espressif serial connection and flashing guide](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32/get-started/establish-serial-connection.html)
3. Keep both devices powered. Select the receiver port and click **Open serial monitor**. A packet rate and RSSI trace indicate the link is producing CSI. The transmitter can run on USB power without using a host serial port.

The receiver runs a dedicated WPA2 SoftAP on channel 6. The transmitter joins and sends ordinary UDP packets every 40 ms. The receiver keeps 128-value legacy long training field (LLTF) CSI from its associated station and sends it on UART at 460800 baud. The log uses a versioned `WISPY` JSON-line protocol. Set a unique SSID and password in both firmware builds when operating multiple pairs within range. [ESP-IDF CSI documentation](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32/api-guides/wifi.html#wi-fi-channel-state-information)

### Rebuild the firmware

The bundled images include the bootloader, partition table, and app segments together with their SHA-256 checksums. To customize either role, start an ESP-IDF 5.5 shell, edit the defaults in `firmware/main/Kconfig.projbuild` or set them through ESP-IDF configuration, then build from the repository root.

```sh
python app/build_firmware.py
```

`app/workspace/firmware/` holds the build directories and the generated per-role `sdkconfig` files. ESP-IDF keeps values in existing `sdkconfig` files across rebuilds. Apply the same SSID, password, and channel to both roles when editing these settings. The dashboard loads the packaged images on the next flash. [Espressif build and flash-arguments documentation](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32/api-guides/build-system.html)

## Collect labeled data

Use a pseudonymous participant code and a stable room or layout code. Capture empty room, walking, standing, sitting, hand movement, and simulated sudden falls across independent sessions. Use the approved participant and simulated-fall protocol for your study. Record trial conditions such as board placement, distance, orientation, and execution order in the session notes.

Start recording with no assigned activity. Click its marker immediately before each trial, then switch to **Unlabeled / transition** when the trial ends. Clicking the same activity again creates a new interval ID. Stop to finish the CSV and the JSON session manifest. Labeled intervals need to span complete analysis windows. For short fall events, use a shorter analysis window and review the marker timing so the labeled windows cover the event.

The packet CSV uses the original notebook's leading fields and adds host elapsed time, device time, sequence, peer MAC, first-word validity, participant, room, and source. The JSON manifest includes the timestamped activity markers. Files are saved under `app/workspace/captures/`. If a receiver disconnects or reboots, the dashboard closes the active session. A `.csv.part` file may remain after an abrupt process exit and can be inspected manually.

The standalone collector uses the same file format and marker codes. Disconnect the dashboard monitor before opening the same receiver port from the CLI.

```sh
python app/collect.py --list-ports
python app/collect.py --port COM5 --subject P01 --room room1
python app/collect.py --port COM5 --subject P01 --room room1 --label walking --seconds 25
```

## Train and evaluate

In **Activity models**, select participant holdout for subject-independent evaluation. Use session holdout for an initial experiment with one participant and multiple independent recordings. Training and held-out groups must both cover every activity being evaluated. If a holdout code is omitted, the trainer selects an eligible group by descending code order before fitting any model.

The trainer uses complete, non-overlapping windows, defaults to three seconds and 12 packets per window, and excludes unlabeled or mixed-interval windows. It extracts RSSI statistics and CSI magnitude and motion features. Logistic regression is the default classifier. When development data supports at least two full-class group validation folds, the trainer compares it with Extra Trees by macro F1. The held-out group supplies accuracy, balanced accuracy, macro F1, a confusion matrix, and window predictions. Use **Enable live prediction** after training to classify incoming windows. Live scores are model outputs and can vary with the placement and capture conditions.

```sh
python app/train_activity.py app/workspace/captures --group-by subject --test-group P03 --out app/workspace/models/p03-study
```

The CLI also accepts the existing ZIP as an offline pipeline check using `--group-by session`. That dataset only supports its recorded classes and has a different CSI width from the new firmware. Its model is for offline analysis. New activity recognition results require labeled captures from the ESP32 pair. Runtime datasets and trained models stay in the ignored `workspace/` directory.
