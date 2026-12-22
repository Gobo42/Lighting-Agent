-- Run once on an existing lightingagent database after taking a backup.
-- The controller release using script modes requires these columns.
USE lightingagent;

ALTER TABLE scripts ADD COLUMN IF NOT EXISTS mode ENUM('white','colour') NULL AFTER twilight;
ALTER TABLE commands ADD COLUMN IF NOT EXISTS target_mode ENUM('white','colour') NULL AFTER value_json;

-- Preserve the intended mode of scripts that already use one color track.
UPDATE scripts s SET mode='white'
WHERE s.mode IS NULL
  AND EXISTS (SELECT 1 FROM keyframes k WHERE k.script_id=s.id AND k.action='color_temperature')
  AND NOT EXISTS (SELECT 1 FROM keyframes k WHERE k.script_id=s.id AND k.action='color_hsv');
UPDATE scripts s SET mode='colour'
WHERE s.mode IS NULL
  AND EXISTS (SELECT 1 FROM keyframes k WHERE k.script_id=s.id AND k.action='color_hsv')
  AND NOT EXISTS (SELECT 1 FROM keyframes k WHERE k.script_id=s.id AND k.action='color_temperature');
