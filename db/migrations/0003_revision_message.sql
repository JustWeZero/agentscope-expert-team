ALTER TABLE revision ADD COLUMN message text
    CHECK (char_length(message) BETWEEN 1 AND 32000 AND message ~ '[^[:space:]]');
