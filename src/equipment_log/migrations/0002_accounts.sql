-- Staff accounts and login sessions.

CREATE TABLE account (
    id INTEGER PRIMARY KEY,
    staff_id TEXT NOT NULL UNIQUE COLLATE NOCASE,
    role TEXT NOT NULL CHECK (role IN ('inspector', 'maintenance', 'admin')),
    pin_salt BLOB NOT NULL,
    pin_hash BLOB NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    created_at TEXT NOT NULL
);

-- Only a hash of the cookie value is stored, so a copy of the database does not contain usable sessions.
CREATE TABLE session (
    token_hash TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES account (id),
    expires_at TEXT NOT NULL
);
