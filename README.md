# GPMetro Bus Stop Departure Board

<p align="center">
  <img alt="Light" src="docs/Assembly 1.png" width="45%">
&nbsp; &nbsp; &nbsp; &nbsp;
  <img alt="Dark" src="docs/001-deployed2.jpg" width="45%">
</p>

The goal of this project is to create a relatively low cost standalone live departure board for Portland Metro bus stops. This design uses an ESP32, LTE modem, e-ink display, and large LiFePo4 cell recharged via solar.

```mermaid
graph TD;

    A[GPMetro GTFS Feed] --> B["Board server (server/) parses GTFS and estimates departures"];

    C[ESP-32 Based display at bus stop] -->|"LTE sync every 6 min: telemetry up"| B;
    B -->|"departures + control fields down"| C;
    B -->|"Telemetry (Batt/Solar voltage, temp, LTE signal, status, etc.)"| D["Grafana Cloud"];
```

The board wakes every 90 s to redraw the countdowns from the departures it has, and every 6 minutes (or when the
server says) syncs with the server via an LTE modem. Buffered per-wake telemetry
is sent to the server and the stop's departures come down. Between syncs the modem is in sleep. See [docs/lte.md](docs/lte.md).

## Electrical Topology
### [Read more here](docs/electricalTopology.md)

The below image is of the Version 1 internals which are currently deployed, with the exception of the LTE modem.

![Internals](docs/V1-internals.jpg)

## Display

A Good Display GDEM075T41WT: a 7.5", 800x480 black/white e-paper panel rated for -25°C to 50°C. Specs, firmware notes and wiring are in [docs/display.md](docs/display.md).

## Upcoming hardware, software, and firmare improvements
- Use the battery monitor in the powerFeather to report battery stats out to the server (SOC, temp, etc.)
- Use a backplane to make the electronics more easily swappable
- CAD a mount for the display that holds it against the front plastic for easier maintenance
- Revise the wifi scanning to match the channels that we've been seeing busses on
- Use the wifi scanning to remove a bus from the list if it's at the stop (scan more when the bus is near?)
- Use the wifi data to improve the drift model/estimation
- Adjust the nighttime period to match when there are busses at the stop (stay on past 11 if there are busses)
- Dynamically adjust the refresh time/consider refreshing and/or syncing LTE at a different rate
- Improve the server's front page to be a simpler summary of the system performance, then make it possible to drill into the details from there. Add a link tot the github and some visuals
- Add pictures of the departure board to this readme.

## On LLMs
- As is fairly obvious, Claude wrote and edited a large amount of the code in this project. The content of this README and any text on www.DevinMalanaphy.com were NOT written by an LLM however. Also, any communications from myself are my own, not written by an LLM.