# GPMetro Bus Stop Departure Board

![Prototype departure board design](docs/Assembly%201.png)
The goal of this project is to create a relatively low cost standalone live departure board for Portland Metro bus stops. This design uses an ESP32, e-ink display, and large LiFePo4 cell recharged via solar.

```mermaid
graph TD;

    A[GPMetro GTFS Feed] --> B["Board server (server/) parses GTFS and estimates departures"];

    C[ESP-32 Based display at bus stop] -->|"LTE sync every 6 min: telemetry up"| B;
    B -->|"departures + control fields down"| C;
    B -->|"Telemetry (Batt/Solar voltage, temp, LTE signal, status, etc.)"| D["Grafana Cloud"];
```

The board wakes every 90 s to redraw the countdowns from the departures it has, and every 6 minutes (or when the
server says) brings up a SIM7080G LTE-M modem for one HTTP exchange with the server: its buffered per-wake telemetry
goes up, the stop's departures come down. Between syncs the modem sleeps in PSM. See [docs/lte.md](docs/lte.md).

## Electrical Topology

![Internals](docs/V1-internals.jpg)

### [Read more here](docs/electricalTopology.md)

## Display

A Good Display GDEM075T41WT: a 7.5", 800x480 black/white e-paper panel rated for -25°C to 50°C. Specs, firmware notes and wiring are in [docs/display.md](docs/display.md).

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

### Arduino/ESP32 Libraries
**GxEPD2** - E-Ink display driver  
**TinyGSM** - TCP over the SIM7080G modem (the HTTP request is written by hand in board-sync.cpp)  
**ArduinoJson**  
**ESP32Time**

### Improvements for rev 2:
- Use backplane bracket inside the waterproof case so servicing is easier
    - Attach display to backplane instead of the front of the case
    - Attach all other bits to the backplane so it can be swapped out easily if needed
- ~~Cellular connectivity~~ (done, see docs/lte.md)
- Use [powerfeather ESP32](https://powerfeather.dev/)
- ~~OTA updates, versioning~~ (done: over a local WiFi network, see docs/ota.md and docs/versioning.md)