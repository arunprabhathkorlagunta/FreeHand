CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    config TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memberships (
    subject TEXT NOT NULL,
    project TEXT NOT NULL REFERENCES projects(id),
    PRIMARY KEY (subject, project)
);

CREATE TABLE IF NOT EXISTS credentials (
    subject TEXT PRIMARY KEY,
    digest TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS dev_logins (
    subject TEXT NOT NULL,
    project TEXT NOT NULL,
    environment TEXT NOT NULL CHECK (environment = 'dev'),
    login_url TEXT NOT NULL,
    username TEXT NOT NULL,
    PRIMARY KEY (subject, project),
    FOREIGN KEY (subject, project) REFERENCES memberships(subject, project) ON DELETE CASCADE
);
