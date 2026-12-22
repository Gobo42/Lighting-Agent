-- Run once as a MariaDB administrator if the original lightingagent schema
-- was already created. Stop lighting-agent first and take a database backup.
USE lightingagent;

ALTER TABLE scripts
  ADD COLUMN IF NOT EXISTS latitude DECIMAL(9,6) NULL,
  ADD COLUMN IF NOT EXISTS longitude DECIMAL(9,6) NULL,
  ADD COLUMN IF NOT EXISTS twilight ENUM('civil','nautical','astronomical') NOT NULL DEFAULT 'civil';

ALTER TABLE keyframes
  DROP CONSTRAINT IF EXISTS keyframes_time,
  DROP INDEX IF EXISTS keyframes_order,
  ADD COLUMN IF NOT EXISTS anchor ENUM('clock','dawn','sunrise','noon','sunset','dusk') NOT NULL DEFAULT 'clock',
  ADD COLUMN IF NOT EXISTS offset_seconds SMALLINT NOT NULL DEFAULT 0,
  ADD CONSTRAINT keyframes_time CHECK (
    (anchor='clock' AND at_second < 86400 AND offset_seconds=0) OR
    (anchor<>'clock' AND at_second=86400 AND offset_seconds BETWEEN -7200 AND 7200)
  ),
  ADD UNIQUE KEY keyframes_order (script_id,device_id,action,anchor,at_second,offset_seconds);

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
