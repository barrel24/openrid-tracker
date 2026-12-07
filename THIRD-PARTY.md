# Third-party notices

The project's PolyForm Noncommercial licence applies to original OpenRID Tracker code. Third-party components and assets retain their own licence and notice requirements.

The receiver format was reviewed against [OpenDroneID Core C](https://github.com/opendroneid/opendroneid-core-c), licensed under Apache-2.0, and the OpenDroneID community's reference examples. The candidate uses its own decoder. [HA OpenDroneID](https://github.com/jleinenbach/ha-opendroneid) is a related Home Assistant BLE integration, with no code identified in this candidate.

The server uses FastAPI, Uvicorn, PySerial and Eclipse Paho MQTT under their respective licences. The optional web map uses locally deployed Leaflet, Leaflet.heat and Chart.js. The Home Assistant map card uses browser SVG and optionally OpenStreetMap tiles. Tile attribution stays visible when enabled. The candidate contains no bundled third-party browser libraries or tiles.

ESP32 firmware builds use Espressif's Arduino ESP32 core and its dependencies. A source and binary redistribution audit, including a licence inventory for the exact build and required notices, remains open. No firmware binaries are included in this candidate.

The original project and this candidate were developed with AI assistance.
