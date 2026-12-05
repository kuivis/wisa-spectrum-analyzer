# WiSA Spectrum Monitor

A lightweight, browser-based 5 GHz RF spectrum and WLAN monitoring tool for Linux, built to investigate wireless audio interference in WiSA systems using the spectral scanning capabilities of Qualcomm Atheros Wi-Fi adapters.

The tool reads raw FFT measurements from the Linux `ath10k` driver, rather than relying solely on decoded Wi-Fi frames. It combines a live RF spectrum, a scrolling waterfall, and historical WLAN channel information to help identify RF activity that may coincide with audio dropouts or access point channel changes.

No external Python packages, dedicated spectrum analyzer, or cloud service are required. Compatible hardware and firmware are required for live measurements.

> **Important:** This is an experimental RF diagnostic tool, not a calibrated spectrum analyzer or a WiSA protocol decoder. It can help identify candidate interference frequencies, but cannot prove that a signal originates from WiSA.

## Features

- Live RF spectrum and time-aligned frequency waterfall with mean and peak estimated spectral levels.
- 128- or 256-bin hardware FFT configuration and configurable display frequency grid.
- Passive scanning while connected to Wi-Fi, fixed-frequency capture, and dedicated frequency sweeping.
- Explicit frequency lists, scan range selection, and independent display range selection.
- WLAN waterfall aligned with the RF waterfall, with three visualization modes:
  - Strongest detected WLAN signal (RSSI).
  - Colored WLAN coverage blocks with SSID labels.
  - Selectable individual WLAN coverage.
- WLAN channel-history timeline and automatic channel/bandwidth change events.
- Configurable detection persistence, RSSI filtering, hidden SSID filtering, and heuristic virtual BSSID grouping.
- Baseline subtraction and manual event markers for WiSA power changes or audio dropouts.
- FFT sample counts and coverage information; missing samples are displayed in grey rather than as low RF power.
- Raw binary FFT recording, WLAN metadata, JSON export, and single-capture replay.
- Simulation mode for trying the dashboard without compatible hardware.
- Local web interface with incremental updates and no external frontend dependencies.

## Hardware and software requirements

| Requirement | Details |
| --- | --- |
| Operating system | Linux |
| Python | Python 3 (standard library only) |
| Wireless adapter | Compatible Qualcomm Atheros chipset using `ath10k` |
| Kernel | `CONFIG_ATH10K_DEBUGFS` and `CONFIG_ATH10K_SPECTRAL` enabled |
| Utilities | `iw`; `iproute2` for dedicated monitor-mode setup |
| Permissions | Root privileges for live capture and radio configuration; not needed for demo or readable capture replay |
| Browser | Modern browser with JavaScript and Canvas support |

### Hardware compatibility

The project was developed using the following hardware and environment:

| Component | Configuration |
| --- | --- |
| Wireless adapter | Killer Wireless 1535 |
| Chipset | Qualcomm Atheros QCA6174 (rev 32) |
| Driver | `ath10k_pci` |
| Distribution | Omarchy (Arch Linux based) |

Valid 128-bin FFT records and off-channel spectral samples have been obtained on this hardware. Live fixed-frequency and dedicated sweep modes, and operation with 256 bins, still require hardware verification. Other `ath10k` devices may work, depending on their firmware and kernel configuration. Other driver families (including `ath9k` and `ath11k`) are not supported by this implementation.

The script expects type-3 ath10k spectral records and the debugfs interface described below.

## Installation

Clone this repository, then run the commands from its directory. The application is contained in [`wisa_spectrum.py`](wisa_spectrum.py).

```bash
git clone https://github.com/kuivis/wisa-spectrum-analyzer.git
cd wisa-spectrum-analyzer
```

**Arch Linux / Omarchy:**

```bash
sudo pacman -S --needed python iw iproute2
```

**Debian / Ubuntu:**

```bash
sudo apt update
sudo apt install python3 iw iproute2
```

No `pip install`, virtual environment, or build step is needed.

### Try the demo first

```bash
python3 wisa_spectrum.py --demo --interval 0.5
```

Open <http://localhost:8766> in your browser. The demo generates synthetic spectral measurements, overlapping WLANs, and simulated WLAN channel changes. Stop the program with `Ctrl+C`.

### Check your wireless adapter

```bash
# Find the wireless interface name and PHY number.
iw dev

# Identify the adapter and kernel driver (requires pciutils).
lspci -k | grep -A 4 -i network

# Check the kernel configuration, if exposed by your distribution.
zgrep -E 'CONFIG_ATH10K_(DEBUGFS|SPECTRAL)' /proc/config.gz

# Find the spectral scanning interfaces.
sudo find /sys/kernel/debug/ieee80211/ -name 'spectral*'
```

A compatible setup should expose files similar to:

```text
/sys/kernel/debug/ieee80211/phy0/ath10k/spectral_scan_ctl
/sys/kernel/debug/ieee80211/phy0/ath10k/spectral_scan0
/sys/kernel/debug/ieee80211/phy0/ath10k/spectral_bins
/sys/kernel/debug/ieee80211/phy0/ath10k/spectral_count
```

If debugfs is not mounted, check `mountpoint /sys/kernel/debug` and, if appropriate for your system, mount it using `sudo mount -t debugfs debugfs /sys/kernel/debug`. Mounting debugfs does not enable missing driver or firmware features. If `/proc/config.gz` is unavailable, consult your distribution's kernel configuration.

The existence of these files does not guarantee that the firmware returns usable spectral data.

## Quick start

Replace `wlp58s0` in the examples with your own wireless interface name from `iw dev`.

```bash
sudo python3 wisa_spectrum.py --interface wlp58s0
```

Open <http://localhost:8766>. By default, the application passively scans all enabled 5 GHz primary frequencies reported by the wireless adapter. It can remain associated with your normal WLAN, although repeated scans may affect connectivity and throughput.

To focus on a smaller region and improve frequency detail:

```bash
sudo python3 wisa_spectrum.py \
    --interface wlp58s0 \
    --freq-range 5620:5660 \
    --view-range 5600:5680 \
    --bins 256 \
    --grid-step 0.1 \
    --interval 0.1 \
    --refresh 0.25 \
    --history 300
```

This selects supported primary frequencies at 5620, 5640 and 5660 MHz (channels 124, 128 and 132), where available. These are example investigation frequencies, **not fixed WiSA channels**.

## Operating modes

| | Passive (`passive`) | Fixed (`fixed`) | Sweep (`sweep`) |
| --- | --- | --- | --- |
| Normal Wi-Fi connection | Can remain connected | Dedicated radio required | Dedicated radio required |
| Frequency selection | Passive Wi-Fi scan | One primary frequency | Cycle through selected frequencies |
| Receiver width | Driver controlled | 20 / 40 / 80 MHz | 20 / 40 / 80 MHz |
| Waterfall row | Completed scan | FFT time window | FFT time window at one tuned frequency |
| WLAN discovery and history | Yes | No | No |
| Primary use | Correlating RF and WLAN activity | Investigating short bursts | Focused RF-only frequency scanning |

### Passive mode (default)

```bash
sudo python3 wisa_spectrum.py \
    --interface wlp58s0 \
    --mode passive \
    --freq-range 5500:5700 \
    --bins 256 \
    --grid-step 0.25 \
    --interval 0.2
```

The program enables background spectral capture, triggers a passive `iw` scan, drains the FFT relay while the scan runs, and collects nearby WLAN information. Scan order rotates between sweeps. Background FFT records from the associated WLAN may also be included, even if its frequency is outside the requested scan range.

### Prepare a dedicated monitor interface

Fixed and sweep modes are experimental and require an already configured, UP monitor interface. The application does not automatically disconnect or reconfigure your network manager.

> These steps interrupt Wi-Fi on the selected radio. Use a local terminal or an independent wired connection. Do not disconnect the interface carrying your remote SSH session. Stop or unmanage the interface using the network manager that controls it.

Check which service is running:

```bash
systemctl is-active iwd NetworkManager
```

For NetworkManager, release the interface:

```bash
sudo nmcli device set wlp58s0 managed no
```

For a system managed directly by iwd, temporarily stopping iwd may be necessary (this can affect other wireless connections):

```bash
sudo systemctl stop iwd
```

Then switch the interface to monitor mode:

```bash
sudo ip link set wlp58s0 down
sudo iw dev wlp58s0 set type monitor
sudo ip link set wlp58s0 up
iw dev
```

Ensure that no other interface on the same physical radio remains associated with a WLAN.

### Fixed-frequency mode

```bash
sudo python3 wisa_spectrum.py \
    --interface wlp58s0 \
    --mode fixed \
    --freqs 5640 \
    --width 20 \
    --bins 256 \
    --grid-step 0.1 \
    --fft-window 0.1 \
    --refresh 0.25 \
    --history 600
```

The radio stays tuned to the selected channel, attempting to collect background FFT data in nominal 100 ms host-time windows. Exactly one primary frequency must be selected. No WLAN discovery is performed in this mode.

### Dedicated sweep mode

```bash
sudo python3 wisa_spectrum.py \
    --interface wlp58s0 \
    --mode sweep \
    --freq-range 5500:5700 \
    --width 20 \
    --dwell 0.2 \
    --fft-window 0.1 \
    --bins 256 \
    --grid-step 0.1 \
    --refresh 0.25 \
    --history 600
```

The radio visits the selected frequencies for approximately 200 ms each, with nominal 100 ms FFT windows. Each row represents a single-channel window, not a simultaneous measurement of the full band. Tuning, buffering and processing introduce additional delays.

For 40 or 80 MHz capture, the script maps primary frequencies to standard contiguous channel blocks, checks that their constituent channels are enabled, and avoids repeatedly tuning to the same block. Wider blocks may extend beyond the selected primary-frequency bounds. The kernel and firmware ultimately determine whether a tuning request is allowed.

### Restore normal Wi-Fi

Stop the application with `Ctrl+C`, then restore the interface type:

```bash
sudo ip link set wlp58s0 down
sudo iw dev wlp58s0 set type managed
sudo ip link set wlp58s0 up
```

Restore the network management service that you changed earlier:

```bash
# NetworkManager:
sudo nmcli device set wlp58s0 managed yes

# OR iwd, if it was previously running:
sudo systemctl start iwd
```

Reconnect to your WLAN if it does not reconnect automatically. The application attempts to disable spectral capture and restore the original FFT bin setting on shutdown; it does not restore the interface type itself.

## Command-line reference

Run `python3 wisa_spectrum.py --help` for the built-in reference.

| Option | Default | Description |
| --- | --- | --- |
| `--interface INTERFACE` | `wlp58s0` | Linux wireless interface. |
| `--mode {passive,fixed,sweep}` | `passive` | Acquisition mode. |
| `--freqs F1,F2,...` | All enabled 5 GHz channels in live mode | Comma-separated integer primary frequencies in MHz. |
| `--freq-range LOW:HIGH` | All enabled 5 GHz channels in live mode | Inclusive scan bounds in MHz; alias `--scan-range`. Mutually exclusive with `--freqs`. |
| `--bins {128,256}` | `128` | Requested hardware FFT bin count. |
| `--interval SECONDS` | `2` passive; `0` dedicated | Delay after a completed scan or sweep; range 0–3600 s. Must be zero in fixed mode. |
| `--width {20,40,80}` | `20` | Nominal receiver width in fixed/sweep modes only. |
| `--dwell SECONDS` | `0.5` | Per-channel dwell in sweep mode only; 0.05–60 s. |
| `--fft-window SECONDS` | `0.1` fixed; dwell duration in sweep | Host-time FFT aggregation window; 0.05–60 s, no longer than dwell in sweep mode. Dedicated modes only. |
| `--grid-step MHZ` | `0.5` | Display-grid spacing; 0.05–10 MHz. |
| `--view-range LOW:HIGH` | Automatic | Display-only frequency bounds in MHz. Does not change radio tuning. |
| `--refresh SECONDS` | `2` | Browser polling interval; 0.1–60 s. |
| `--history ROWS` | `120` | Retained waterfall rows; 1–3000. |
| `--port PORT` | `8766` | Local HTTP port; 1–65535. |
| `--record-dir DIRECTORY` | Off | Write raw FFT and metadata files for each measurement row. |
| `--demo` | Off | Use synthetic measurements; no root or hardware required. |
| `--replay FILE` | Off | Display one aggregated row from a saved binary capture. |
| `-h`, `--help` | | Show usage. |

Range arguments use `LOW:HIGH` with `4900 <= LOW < HIGH <= 5900`. Live automatic discovery selects enabled integer frequencies between 5150 and 5895 MHz reported by `iw`. Unsupported/disabled frequencies and invalid combinations are rejected. Fixed mode needs an explicit frequency or a range selecting exactly one primary frequency. Demo and replay are mutually exclusive; replay uses the passive mode argument.

### Scan range versus view range

- `--freq-range 5500:5700` selects supported primary frequencies for acquisition.
- `--view-range 5480:5720` controls which part of the spectrum is rendered and retained on the display grid.
- `--freqs 5500,5640,5765` selects non-contiguous frequencies explicitly.

The view range can be wider or narrower than the scan range. In passive mode, background FFT samples can occur outside the requested scan frequencies. Unsampled parts of the visible spectrum remain empty.

## Resolution and performance

### Frequency resolution

The ath10k spectral records can report spans of 22, 44 or 88 MHz for nominal 20, 40 or 80 MHz channels. The following values are nominal bin spacing based on those reported spans and the requested bin count:

| Nominal channel width | 128 bins | 256 bins |
| --- | ---: | ---: |
| 20 MHz | 171.9 kHz | 85.9 kHz |
| 40 MHz | 343.8 kHz | 171.9 kHz |
| 80 MHz | 687.5 kHz | 343.8 kHz |

Actual resolution depends on the FFT records the firmware produces. Check the **FFT coverage** table for the returned widths and bin counts. A finer display grid does not create additional measured frequency information.

For detailed analysis of a narrow band, try `--bins 256 --grid-step 0.1` with a narrow `--view-range`. Broader scans may be better served by a 0.25 or 0.5 MHz grid.

### Temporal resolution

In passive mode, a row is published after a completed scan. `--interval` adds a delay after that scan, rather than setting a fixed sample rate. Reducing the number of scanned channels generally improves revisit time.

In fixed and sweep modes, `--fft-window` sets a target host-time aggregation window. `--dwell` controls the duration of a channel visit in sweep mode. A sweep with 11 separate tuned channels and a 0.2-second dwell has a nominal dwell total of 2.2 seconds, excluding overhead.

`--refresh` controls browser polling only, not hardware acquisition. `--history` is a row count, not a number of seconds. The dashboard uses timestamps rather than assuming a constant row duration.

Fine grids and long histories increase CPU, memory, JSON transfer and rendering costs. The application rejects configurations exceeding six million grid points times history rows. If that happens, narrow the view range, increase the grid step, or reduce history.

## Using the dashboard

| View | What it shows |
| --- | --- |
| Latest spectrum | Estimated spectral level across frequencies in the latest measurement row. |
| RF waterfall | Spectral level over frequency and time, newest row at the top. Grey means not sampled. |
| WLAN waterfall | Advertised WLAN channel coverage, aligned with the RF waterfall. |
| WLAN channel history | Selected WLANs and their observed channel/bandwidth history, oldest to newest. |
| WLAN changes | Detected channel changes and discovery events within the retained history. |
| FFT coverage | Centre frequency, spectral width, bin count and sample count for the latest row. |
| Nearby WLANs | SSID/BSSID, primary frequency, RSSI, advertised or inferred width, and observation age. |

Choose **Mean**, **Peak**, or **Mean minus baseline** in the RF metric selector. Peak is useful for short bursts captured during a window; mean is useful for more persistent activity. Use the low/high color-scale controls to adjust contrast.

The WLAN waterfall defaults to **Strongest signal (RSSI)**, with a minimum RSSI of -85 dBm, grouping of likely virtual BSSIDs, hidden standalone SSIDs filtered out, and expiry after three consecutive missed sweeps. Change the mode or select individual radios to inspect overlaps and channel changes. Held or uncertain detections are dimmed. Inferred channel widths have dashed edges. Grouping is heuristic and can be disabled if distinct APs are being combined.

Hover over the waterfalls to inspect the corresponding time, frequency, RF value, and overlapping WLANs. Manual and automatic channel-change markers help correlate events across the views.

**WLAN coverage is not measured airtime.** It represents a network's advertised channel allocation and beacon RSSI, not how much it is transmitting at any given moment. Cached scan results and missed beacons can make observations uncertain. A missing WLAN is not proof that its transmitter is off.

## Investigating WiSA interference

Use passive mode for the initial investigation, because it collects both RF spectra and WLAN discovery data.

1. Place the laptop near the WiSA transmitter or receiving speaker, keeping its position constant throughout the test.
2. Power off the WiSA equipment and collect several complete scans of background RF activity.
3. Click **Set baseline (last 5 rows)** and select **Mean minus baseline**.
4. Add a manual event marker, power on the WiSA equipment, and play continuous audio from an offline or wired source.
5. Look for new spectral activity, especially where there is no corresponding detected WLAN coverage. Examine both mean and peak levels and verify that the frequency actually has FFT samples.
6. Mark any audible dropouts. Compare their timestamps and frequencies with the WLAN waterfall, channel timeline, and RF changes.
7. Power off the WiSA equipment again and repeat the experiment to see whether the candidate signal consistently disappears and returns. WiSA may change its operating frequency between tests.
8. Narrow the scan to candidate frequencies. If necessary, switch to dedicated fixed mode to study short bursts, or change the channel, width or power of an AP you control and repeat the test.

The baseline is a browser-local average of recent mean-level rows, compared with later measurements on the same frequency grid. It is not a calibrated RF reference. Keep hardware settings, position, scan range, and capture mode consistent during comparisons. Export important observations before refreshing or closing the browser tab.

### Interpreting results

| Observation | Possible interpretation |
| --- | --- |
| New RF activity repeatedly appears when WiSA is switched on | Candidate WiSA-related activity; confirm with repeated controlled tests. |
| Audio dropouts coincide with a WLAN channel change | Possible frequency overlap; investigate the AP and its advertised bandwidth. |
| Strong RF signal without detected WLAN coverage | Could be WiSA, an undetected WLAN/client, or another RF source. |
| No samples from a frequency | Acquisition gap, not evidence that the frequency is quiet. |
| Strong WLAN RSSI | Potentially relevant nearby transmitter, but not proof of high airtime or interference. |

## Recording and replay

Save raw FFT records and metadata alongside a live experiment:

```bash
sudo python3 wisa_spectrum.py \
    --interface wlp58s0 \
    --freq-range 5500:5700 \
    --record-dir ./captures
```

Each measurement row creates files sharing a timestamp-based name:

```text
captures/
  <timestamp>.bin         # raw ath10k FFT records
  <timestamp>.wlan.json   # WLAN scan metadata
  <timestamp>.meta.json   # time, tuning information and acquisition mode
```

Recordings can consume substantial disk space at high sample rates. Files created with `sudo` may be owned by root.

Replay one capture without radio access:

```bash
python3 wisa_spectrum.py --replay /path/to/capture.bin
```

Matching metadata sidecars are loaded when present. Replay aggregates a single binary file into one waterfall row; it does not replay a whole recording directory as a time series.

The **Export JSON** button exports the dashboard's retained measurements and browser-side experiment data. Raw recording does not save browser-local markers or baseline settings automatically.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No enabled 5 GHz frequencies discovered | Check `iw dev`, `iw phy phy0 info`, the selected interface and regulatory domain (`iw reg get`). Use the actual PHY number. |
| No spectral relay found | Check driver, kernel configuration, debugfs mount, firmware and hardware compatibility. |
| Scan errors or `Device or resource busy` | Another scan or radio-management operation may be in progress. Increase `--interval`, reduce the selected frequencies, and avoid competing scan tools. |
| Grey frequency bands or zero FFT samples | Inspect FFT coverage; try fewer channels, 128 bins, a longer dwell/window in dedicated mode, or different supported frequencies. |
| Fixed/sweep mode refuses to start | Confirm that the monitor interface is UP and no interface on the same PHY remains associated. |
| Tuning fails with 40/80 MHz width | Try `--width 20`; wider blocks may include disabled channels or be unsupported by the kernel/firmware. |
| Dashboard is slow | Narrow `--view-range`, increase `--grid-step`, reduce `--history` or increase `--refresh`. |
| HTTP port is already in use | Stop the old instance or use `--port 8767` and open the corresponding URL. |
| Wi-Fi stops working after dedicated capture | Restore managed interface type and the original network manager as described above. |

Useful diagnostic commands:

```bash
iw dev wlp58s0 info
iw phy phy0 info
sudo dmesg | grep -Ei 'ath10k|spectral' | tail -50
python3 wisa_spectrum.py --help
```

If a process was forcibly terminated and spectral scanning remains enabled, stop all capture processes and disable it manually using the correct PHY path:

```bash
echo disable | sudo tee /sys/kernel/debug/ieee80211/phy0/ath10k/spectral_scan_ctl
```

Use only frequencies and operating configurations permitted by your local regulations. The application does not bypass regulatory restrictions.

## Implementation overview

```mermaid
flowchart LR
    A[ath10k spectral relay] --> C[Python FFT decoder]
    B[iw passive WLAN scan] --> D[WLAN parser]
    C --> E[Mean / peak frequency grid]
    D --> F[Measurement history]
    E --> F
    F --> G[Local HTTP JSON endpoint]
    G --> H[Browser spectrum and waterfalls]
    H --> I[WLAN history and event correlation]
```

The decoder reads type-3 TLV FFT records and derives approximate per-MHz power from the reported noise, RSSI and normalized FFT magnitudes. Measurements are aggregated by centre frequency, reported width and bin count, then mapped to a common frequency grid. The extra spectral edges of 22/44/88 MHz records are cropped to nominal channel coverage. Overlapping spans retain the stronger estimate.

The frontend is embedded in the Python script and uses HTML Canvas and JavaScript. The local HTTP server serves the dashboard and incremental JSON measurement history. No measurement data is sent to an external service by the application.

## Limitations and security

- A single radio cannot observe the entire 5 GHz band simultaneously. Off-channel scanning and sweeping have observation gaps.
- The reported spectral levels are uncalibrated estimates, not absolute calibrated dBm or a measurement of channel utilization.
- Firmware background sampling can be biased by radio activity. Relay buffering, host processing and tuning can affect timing or sample availability.
- Very short RF bursts can be missed. FFT window timestamps are host-side estimates, not precise per-sample hardware timestamps.
- WLAN discovery can miss APs or return cached information. RSSI and advertised channel widths do not measure actual WLAN traffic.
- Dedicated modes do not discover WLANs. Hardware support for these modes and 256-bin acquisition is not guaranteed.
- The HTTP server binds to `127.0.0.1` only and has no authentication or TLS. It is intended for local use. For remote viewing, use a trusted SSH tunnel rather than exposing the server publicly.
- WLAN metadata and recordings may contain SSIDs and BSSIDs belonging to nearby networks. Review or anonymize this information before sharing captures or screenshots publicly.
- Live capture runs with elevated privileges; inspect the script before running it with `sudo` and avoid running untrusted modified versions.

## References

- [Linux wireless documentation — ath10k spectral scanning](https://wireless.docs.kernel.org/en/latest/en/users/drivers/ath10k/spectral.html)
- [Linux kernel — ath10k spectral implementation](https://github.com/torvalds/linux/blob/master/drivers/net/wireless/ath/ath10k/spectral.c)
- [Linux kernel — spectral sample structures](https://github.com/torvalds/linux/blob/master/drivers/net/wireless/ath/spectral_common.h)
- [Linux wireless documentation — iw](https://wireless.docs.kernel.org/en/latest/en/users/documentation/iw.html)

## Contributing

Hardware compatibility reports, reproducible bug reports, and improvements are welcome. When reporting an issue, include the chipset, driver, kernel version, command-line options, and relevant error output. An anonymized sample capture can also help reproduce parsing issues.

## License

This project is released under the [MIT License](LICENSE).

WiSA Spectrum Monitor is an independent diagnostic project and is not an official WiSA product.
