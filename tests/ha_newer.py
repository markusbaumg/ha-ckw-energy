"""Let the pinned test plugin run on a newer Home Assistant than it was built for.

`pytest-homeassistant-custom-component` 0.13.375 belongs to Home Assistant
2026.10.4. On 2026.11 it needs two things, and both have to happen before
pytest loads it, so this module is loaded as an early plugin:

    pytest -p tests.ha_newer

* Home Assistant has to be imported first: since 2026.11 its package aliases
  `httpx`, which fails once the plugin's own imports have loaded `httpx`.
* The plugin resets a private function of the `logger` integration after
  every test; 2026.11 no longer has it.

On the pinned Home Assistant version the module changes nothing.
"""

import homeassistant  # noqa: F401 (must be imported before the test plugin)
from homeassistant.components import logger

if not hasattr(logger, "_clear_logger_overwrites"):
    logger._clear_logger_overwrites = lambda: None
