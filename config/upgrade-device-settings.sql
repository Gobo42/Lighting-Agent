-- Run against an existing lightingagent database before starting a controller
-- that reads or writes per-script device settings. Existing scripts default to 1.0.
USE lightingagent;

CREATE TABLE IF NOT EXISTS script_device_settings (
  script_id BIGINT UNSIGNED NOT NULL,
  device_id VARCHAR(64) NOT NULL,
  brightness_scale DECIMAL(6,4) NOT NULL DEFAULT 1.0000,
  PRIMARY KEY (script_id,device_id),
  FOREIGN KEY (script_id) REFERENCES scripts(id) ON DELETE CASCADE,
  FOREIGN KEY (device_id) REFERENCES devices(id),
  CONSTRAINT script_device_brightness_scale CHECK (brightness_scale BETWEEN 0.0100 AND 10.0000)
) ENGINE=InnoDB;
