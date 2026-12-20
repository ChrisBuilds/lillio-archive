CREATE TABLE media(
  source_key TEXT PRIMARY KEY, source_url TEXT NOT NULL,
  activity_date TEXT, media_type TEXT, caption TEXT, filename TEXT,
  sha256 TEXT UNIQUE, size_bytes INTEGER, downloaded_at TEXT
);
INSERT INTO media VALUES('11:image','https://example.test/11.image',
 '2025-01-01','image/jpeg','Sample','downloads/11.jpg','sample',123,'2025-01-01');
CREATE TABLE photos_exports(
  source_key TEXT PRIMARY KEY, sha256 TEXT, filename TEXT, batch TEXT, exported_at TEXT
);
INSERT INTO photos_exports VALUES('11:image','sample','exports/11.jpg','legacy','2025-01-02');
