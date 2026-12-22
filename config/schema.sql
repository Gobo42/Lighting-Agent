-- Run as a MariaDB administrator. Create application accounts separately.
CREATE DATABASE IF NOT EXISTS lightingagent
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE lightingagent;

CREATE TABLE IF NOT EXISTS devices (
  id VARCHAR(64) PRIMARY KEY,
  name VARCHAR(128) NOT NULL,
  adapter VARCHAR(32) NOT NULL,
  mac CHAR(17) CHARACTER SET ascii COLLATE ascii_bin NULL,
  enabled BOOLEAN NOT NULL DEFAULT TRUE,
  capabilities JSON NOT NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  CHECK (JSON_VALID(capabilities))
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS device_state (
  device_id VARCHAR(64) PRIMARY KEY,
  power_on BOOLEAN NULL,
  mode VARCHAR(32) NULL,
  brightness SMALLINT UNSIGNED NULL,
  color_temperature SMALLINT UNSIGNED NULL,
  hue SMALLINT UNSIGNED NULL,
  saturation SMALLINT UNSIGNED NULL,
  color_brightness SMALLINT UNSIGNED NULL,
  observed_at DATETIME(6) NOT NULL,
  last_error VARCHAR(128) NULL,
  FOREIGN KEY (device_id) REFERENCES devices(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS scripts (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL UNIQUE,
  timezone VARCHAR(64) NOT NULL,
  latitude DECIMAL(9,6) NULL,
  longitude DECIMAL(9,6) NULL,
  twilight ENUM('civil','nautical','astronomical') NOT NULL DEFAULT 'civil',
  mode ENUM('white','colour') NULL,
  enabled BOOLEAN NOT NULL DEFAULT FALSE,
  revision BIGINT UNSIGNED NOT NULL DEFAULT 1,
  updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS script_device_settings (
  script_id BIGINT UNSIGNED NOT NULL,
  device_id VARCHAR(64) NOT NULL,
  brightness_scale DECIMAL(6,4) NOT NULL DEFAULT 1.0000,
  PRIMARY KEY (script_id,device_id),
  FOREIGN KEY (script_id) REFERENCES scripts(id) ON DELETE CASCADE,
  FOREIGN KEY (device_id) REFERENCES devices(id),
  CONSTRAINT script_device_brightness_scale CHECK (brightness_scale BETWEEN 0.0100 AND 10.0000)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS solar_days (
  script_id BIGINT UNSIGNED NOT NULL,
  local_date DATE NOT NULL,
  revision BIGINT UNSIGNED NOT NULL,
  status ENUM('available','unavailable') NOT NULL,
  dawn_at DATETIME(6) NULL,
  sunrise_at DATETIME(6) NULL,
  noon_at DATETIME(6) NULL,
  sunset_at DATETIME(6) NULL,
  dusk_at DATETIME(6) NULL,
  calculated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (script_id,local_date),
  FOREIGN KEY (script_id) REFERENCES scripts(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS keyframes (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  script_id BIGINT UNSIGNED NOT NULL,
  device_id VARCHAR(64) NOT NULL,
  at_second MEDIUMINT UNSIGNED NOT NULL,
  anchor ENUM('clock','dawn','sunrise','noon','sunset','dusk') NOT NULL DEFAULT 'clock',
  offset_seconds SMALLINT NOT NULL DEFAULT 0,
  randomize_minutes SMALLINT UNSIGNED NOT NULL DEFAULT 0 CHECK (randomize_minutes <= 720),
  kind ENUM('independent','dependent') NOT NULL,
  action ENUM('power','brightness','color_temperature','color_hsv') NOT NULL,
  value_json JSON NOT NULL,
  FOREIGN KEY (script_id) REFERENCES scripts(id),
  FOREIGN KEY (device_id) REFERENCES devices(id),
  CONSTRAINT keyframes_time CHECK (
    (anchor='clock' AND at_second < 86400 AND offset_seconds=0) OR
    (anchor<>'clock' AND at_second=86400 AND offset_seconds BETWEEN -7200 AND 7200)
  ),
  CONSTRAINT keyframes_json CHECK (JSON_VALID(value_json)),
  UNIQUE KEY keyframes_order (script_id, device_id, action, anchor, at_second, offset_seconds)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS commands (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  request_key VARCHAR(128) NOT NULL UNIQUE,
  device_id VARCHAR(64) NOT NULL,
  source ENUM('scheduler','web','mcp') NOT NULL,
  action ENUM('power','brightness','color_temperature','color_hsv') NOT NULL,
  value_json JSON NOT NULL,
  target_mode ENUM('white','colour') NULL,
  status ENUM('queued','running','applied','failed','unverified','expired') NOT NULL DEFAULT 'queued',
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  due_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  expires_at DATETIME(6) NOT NULL,
  claimed_at DATETIME(6) NULL,
  finished_at DATETIME(6) NULL,
  error_code VARCHAR(64) NULL,
  observed_json JSON NULL,
  FOREIGN KEY (device_id) REFERENCES devices(id),
  CONSTRAINT commands_value_json CHECK (JSON_VALID(value_json)),
  CONSTRAINT commands_observed_json CHECK (observed_json IS NULL OR JSON_VALID(observed_json)),
  KEY commands_ready (status, due_at, id),
  KEY commands_device (device_id, id)
) ENGINE=InnoDB;
