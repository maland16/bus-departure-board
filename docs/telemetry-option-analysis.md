
## Physical Layer Options
- Wifi via ESP32 hardware [ Version 1, retired ]
    - Advantages: Built into the ESP32 hardware, easy to setup and well supported
    - Disadvantages: Wifi is not hugely reliable outdoors, and relying on random public networks as a part of infrastructure isn't great. In practice the deployed board lost about a third of its wake-ups to weak WiFi.
    - WiFi-only boards are no longer supported. WiFi is now only used for firmware updates over a local network, when the server asks for one (see docs/ota.md).
- LoRa via external hardware
    - Advantages: LoRa has far better range and probably better reliability, and there's only one bridge to the internet instead of one on each ESP32. This solution might also be more scalable, though I'm not super familir with the scalability of LoRa used for this purpose
    - Disadvantages: Requires working around bandwith limitations (no photos sent to displays), and requires a gateway to bridge LoRa -> HTTPS. Also requires getting and using specialized LoRa hardware
- Cellular [ Selected for version 2: SIM7080G LTE-M module + Hologram SIM ]
    - Advantages: Reliability, range, throughput. This is what the commercially available products use.
    - Disadvantages: Cost (hardware, subscription), power consumption. Mitigated by syncing every few minutes and keeping the modem in PSM in between; ~15-20 MB/month.
- A secret fourth thing??