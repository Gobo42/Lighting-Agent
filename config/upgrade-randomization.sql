-- Back up the lighting database and stop the controller before upgrading.
USE lightingagent;
ALTER TABLE keyframes ADD COLUMN IF NOT EXISTS randomize_minutes
  SMALLINT UNSIGNED NOT NULL DEFAULT 0 CHECK (randomize_minutes <= 720)
  AFTER offset_seconds;
