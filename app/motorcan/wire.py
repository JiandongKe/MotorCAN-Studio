"""Fixed, host-visible CAN definitions from the current F280039C sources."""
BITRATE = 500_000
DLC = 8
WAVE_IDS = (0x100, 0x101, 0x102)
# These extra groups exist only in the offline simulator. The real BSP has 3 TX mailboxes.
SIM_WAVE_IDS = WAVE_IDS + tuple(range(0x105, 0x10D))
WORD_OFFSETS = (2, 4, 6)
WAVE_ENDIAN = "little"
PARAM_ENDIAN = "little"
STEADY_IDS = (0x103, 0x104)
STEADY_PERIOD = 0.1
EEPROM_REQUEST = 0x600
EEPROM_RESPONSE = 0x580
EEPROM_READ = 1
EEPROM_WRITE = 2
BOOT_REQUEST = 0x610
BOOT_RESPONSE = 0x590
APP_ENTER_ID = 0x611
BOOT_INFO, BOOT_BEGIN, BOOT_DATA, BOOT_FINISH, BOOT_RESET = range(1, 6)
APP_ENTER = 6
BOOT_MAGIC = 0x314C424D
# No diagnostic ID on the physical bus has been confirmed safe.
SIM_DIAGNOSTIC = 0x7E0
REAL_REQUESTS = frozenset((EEPROM_REQUEST, BOOT_REQUEST, APP_ENTER_ID))
