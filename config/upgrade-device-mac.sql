-- Add optional physical-device identity to an existing lightingagent database.
-- Run as a MariaDB administrator before starting a controller that records MACs.
USE lightingagent;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS mac CHAR(17) CHARACTER SET ascii COLLATE ascii_bin NULL;
