DOMAIN = "filora_manager"
API = "https://licence.filorahub.com"
PUBLIC_KEY_B64 = "wtHxW8FJbyg3bwbCk2Ij+t8xtP5liUE7TxZuiYn+Ddc="
PACKAGE = "filora_home"
PANEL_PATH = "filora-home"
CONF_KEY = "licence_key"
CONF_CHANNEL = "channel"
CONF_MODE = "update_mode"  # "ask" (default): nothing is installed before someone in this home presses Update. "auto": set for this home on purpose.
CONF_API = "api_base"
CHECK_HOURS = 6
AUTO_HOURS = range(2, 5)  # an automatic home installs at night
CONFIRM_SECONDS = 86400  # nobody opened the panel after an update: the checks on the hub alone decide
HEALTH_TRIES, HEALTH_WAIT = 12, 10
STATIC_URL = "/filora_manager_static"
