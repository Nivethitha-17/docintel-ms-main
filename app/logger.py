import logging
import os
from .settings import settings

settings.LOG_LEVEL
# level_str = os.environ.get('LOG_LEVEL', 'INFO').upper()

# --- 2. Convert the string to the actual logging level (integer) ---
# We use logging.getLevelName() which is the built-in way to do this.
log_level = logging.getLevelName(settings.LOG_LEVEL)

# Add a safety check in case the user provided an invalid level
if not isinstance(log_level, int):
    print(f"Warning: Invalid LOG_LEVEL '{settings.LOG_LEVEL}'. Defaulting to INFO.")
    log_level = logging.INFO

# --- 3. Configure logging (to console only) ---
# By NOT providing a 'filename', logs go to the console (stderr) by default.
logging.basicConfig(
    level=log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)

# --- 4. Get your logger and use it ---
logger = logging.getLogger(__name__)

# logger.debug("This is a DEBUG message.")
# logger.info("This is an INFO message.")
# logger.warning("This is a WARNING message.")
# logger.error("This is an ERROR message.")