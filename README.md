# KluizDriver (Python)

Erstatning for fanen «KluizDriver» i KluizPCTool. Kjører native på Linux, uten Wine.

    sudo apt install python3-tk
    pip install pyserial
    python3 -m kluizdriver          # kjør fra mappen som ligger over kluizdriver/

Velg port (f.eks. /dev/ttyACM0), 115200 baud, adresse 0x00, og trykk «Koble til».
Brukeren må være i gruppen `dialout`. Test uten maskinvare:
`python3 -m unittest kluizdriver.test_protocol -v`

Innhold: Oversikt (versjon, modul, Enable/Disable, settpunkt), Status (Parameters-registre med
skalering fra originalen), Registre (søk i hele registerkartet, les/skriv, rå tilgang), Logg (TX/RX hex).

## Firmware-fanen
MCU (.srec/.bin med header) og FPGA (.bin). Sletting, programmering og moduskifte er låst bak
avkrysningen «Jeg forstår risikoen». Lesing (modus, verifisering, CRC) er alltid tillatt.
Tester med simulert kort: `python3 -m unittest kluizdriver.test_firmware -v`

## ModemManager
ModemManager sender AT-kommandoer til nye /dev/ttyACM*-porter og kan forstyrre kortet (spesielt under
firmware-oppdatering). Programmet advarer hvis den kjører. Stopp den (`sudo systemctl stop ModemManager`)
eller ignorer enheten permanent med en udev-regel i /etc/udev/rules.d/99-kluiz.rules:

    ATTRS{idVendor}=="1fc9", ATTRS{idProduct}=="0094", ENV{ID_MM_DEVICE_IGNORE}="1"

Kjør `sudo udevadm control --reload`, og koble kortet fra og til.

## Automatisk gjenoppretting (USB-reset)
Hvis USB-forbindelsen til kortet stopper under programmering, kan programmet gjøre en USB-reset
(tilsvarer å plugge ut og inn) og fortsette fra blokken som feilet. Det krever tilgang til USB-enheten.
Installer reglene (både USB-tilgang og ModemManager-unntak) med:

    sudo tee /etc/udev/rules.d/99-kluiz.rules >/dev/null <<'EOF'
    SUBSYSTEM=="usb", ATTR{idVendor}=="1fc9", ATTR{idProduct}=="0094", MODE="0664", GROUP="plugdev"
    ATTRS{idVendor}=="1fc9", ATTRS{idProduct}=="0094", ENV{ID_MM_DEVICE_IGNORE}="1"
    EOF

Kjør `sudo udevadm control --reload && sudo udevadm trigger`, og koble kortet fra og til.

## Konfigurasjon-fanen
* **Feil/varsel (EW):** alle 58 EW-poster (Function, Enable-bitmaske, fire terskler) med målt verdi og aktive flagg.
  Skriver hele blokker som originalen, men bare med de endrede postene byttet ut, og leser tilbake for å verifisere.
* **Kanalkonfigurasjon:** alle felt i «Configuration» per kanal (grenseverdier er merket ▲), generert fra registerkartet.
* Sikkerhetskopi av verdiene før hver skriving lagres i ~/.kluizdriver/backup.
