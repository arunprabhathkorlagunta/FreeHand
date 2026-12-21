# Freehand project catalog

An administrator assigns people to project IDs. **Add a project** in Freehand lists the projects assigned to
the current credential. Choosing one shows its repositories, development variable names and MCP names.
**Set up project** checks access again, downloads the approved configuration and opens a dedicated folder.
A local folder remains available even if the catalog cannot be reached.

## What runs where

| Component | Responsibilities |
| --- | --- |
| Freehand client | Catalog URL, DEV origins, local credentials, workspace, MCP approval, Browser and Docker |
| Catalog service | Check identity and membership. Return one configuration and any assigned DEV account. |
| Project administrator | Manage assignments and nonsecret configuration. Grant Git and MCP access separately. |
| Project services | Authorize each call. Keep cloud and database secrets outside the catalog. |

The supplied service is a local proof of concept using SQLite and personal bearer tokens. A corporate service
can validate the user's SSO access token and map its stable subject to the same membership lookup. The reference
client reads an issued token file. SSO enrollment, automatic renewal and AWS infrastructure are separate work.

## Server API

The [OpenAPI 3.1 specification](project-catalog.openapi.json) includes request authentication, schemas, examples
and errors. Both requests use `Authorization: Bearer <personal-token>`. No username is accepted from the client
as a membership selector. Responses use JSON and `Cache-Control: no-store`.

| Request | Successful response |
| --- | --- |
| `GET /v1/projects` | `subject` and the caller's `projects` with IDs and names. An empty list is valid. |
| `GET /v1/projects/{id}/config` | Identity, project name, repositories, development settings and MCPs. |

Missing or invalid authentication returns 401. A nonexistent or unassigned project returns 404. A database
failure returns 503. The client refuses redirects and responses over 1 MiB. It checks the reviewed version again
before provisioning. A changed configuration must be reviewed again.

## Database

The service runs [this SQLite DDL](../src/freehand/project_schema.sql) when creating its database.
Enable foreign keys for administrative writes. Use a private server directory and a separate database per deployment.

| Table | Key | Stored data |
| --- | --- | --- |
| `projects` | `id` | Display name and shared JSON configuration. Only `env` is allowed under shared `dev`. |
| `memberships` | `(subject, project)` | One grant for one person. The project references `projects.id`. |
| `credentials` | `subject` | Unique token digest. Issuing a replacement invalidates the previous token. |
| `dev_logins` | `(subject, project)` | DEV URL and username. Revoking membership deletes this row. |

A managed implementation can replace the credentials table with SSO validation. In either case, recheck
membership on every configuration request. Freehand rechecks the catalog for DEV sign-in and access to managed
project MCPs. A changed server list, lost membership or unavailable catalog blocks new calls to those MCPs.
Revocation cannot cancel a call already in progress, delete checkouts or revoke independent Git or cloud access.

## Configure the pilot

Run the commands below in a Linux, WSL or macOS shell with this fork installed. Use a private directory outside
your repositories. Save a shared configuration as `project.json`. Substitute your own accessible URLs.
Use an HTTPS or `ssh://git@host/path` Git URL with no embedded credentials. An optional branch applies at clone time.

```json
{
  "id": "WEB-42",
  "name": "Order portal",
  "repositories": [
    {"name": "web", "url": "https://git.example.org/team/web.git", "branch": "main"},
    {"name": "api", "url": "https://git.example.org/team/api.git"}
  ],
  "dev": {"env": {"APP_ENV": "dev", "API_PORT": "8080"}},
  "mcpServers": {
    "status": {"url": "https://tools.example.org/mcp", "headers": {"Authorization": "Bearer ${STATUS_TOKEN}"}}
  }
}
```

Set up the database and enroll a pilot user. The token file is created once with mode 0600. Never commit it.
For a second user, issue into a separate user's private Freehand home.

```bash
umask 077
DB="$HOME/.local/share/freehand-catalog/catalog.sqlite"
mkdir -p "$(dirname "$DB")"
python -m freehand.project_service put --db "$DB" --file project.json
python -m freehand.project_service grant --db "$DB" --subject maya --project WEB-42
python -m freehand.project_service login --db "$DB" --subject maya --project WEB-42 \
  --url http://127.0.0.1:8766/login --username maya@example.org
python -m freehand.project_service issue --db "$DB" --subject maya --out "$(freehand projects endpoint --token-path)"
python -m freehand.project_service serve --db "$DB" --port 8765
```

The optional `login` command assumes a DEV application listening on port 8766. Omit it when there is none.
Use `clear-login` or `revoke` with the same `--db`, `--subject` and `--project` to remove one assignment.
The service listens on loopback. For production, deploy an authenticated HTTPS implementation of the API.

## Open a project

1. Start `freehand web`, choose **Add a project**, select the ID and review the repositories and settings.
2. Choose **Set up project**. Freehand creates `~/FreehandProjects/<server>/<subject>/<id>/`. Each repository
   has a subfolder. A private `.env` holds nonsecret development defaults at the workspace root. Existing
   `.env` files and local edits are preserved. Freehand neither sources the file nor copies it into each repository.
3. In **Settings → MCP servers**, trust the folder and separately approve the reviewed `.freehand/mcp.json`.
   The first message of a new session initializes approved [project servers](usage.md#project-servers).
   When opening an individual Git repository instead, its own root manifest applies.
4. Enable Browser and Docker image builder separately as needed. For DEV sign-in, run
   `freehand projects login` from the workspace root in the active session. Freehand checks membership, requires
   a DEV origin approved at build time and opens the page in the visible Browser. It attempts to prefill a blank
   username field only on the exact login page. Finish the password, SSO or MFA step yourself. The helper
   never submits the form. Use a test account. Browser tools can inspect pages and interact with signed-in sites.

Use **Add a project** again to fetch updates. Newly listed Git repositories are cloned. Existing checkouts are
never pulled, deleted or reset. A changed branch or repository URL for an existing name needs manual review.
The catalog manages the root MCP file. Local edits to it stop refresh. A changed manifest requires new approval.
The workspace is a working directory, not a filesystem sandbox. Use separate user accounts for different people.

The equivalent terminal workflow is

```bash
freehand projects
freehand projects show WEB-42
# Copy the digest from the reviewed response.
freehand projects prepare WEB-42 --digest REVIEWED_DIGEST
# Change to the printed path, trust it in Freehand and review the project MCP file.
freehand mcp approve
```

## Build the client

The source default is `http://127.0.0.1:8765` with DEV origin `http://127.0.0.1:8766`. Only loopback can use
plain HTTP. A release engineer replaces these defaults at build time. Neither a project nor a user setting can
redirect catalog credentials. The token path is specific to the compiled URL.

```bash
python -m pip install . pyinstaller
python scripts/build-project-client.py --url https://catalog.example.org \
  --dev-origin https://dev.example.org --out "$PWD/dist-project"
./dist-project/freehand/freehand projects endpoint
```

Repeat `--dev-origin` for each allowed site. Omit it to disable DEV sign-in. Distribute the entire output
`freehand` folder. The executable targets the OS and architecture used to build it. Use a Linux build inside
WSL on Windows. Docker, Git, Chrome and npm remain host dependencies for their respective features.

Only the local workspace parent can be changed with `project_catalog.root` in personal settings. For an
offline fixture with a loopback catalog, `project_catalog.allow_local_repos: true` also permits `file:///`
Git URLs. Leave it off for real projects. The pilot stores no application passwords. Keep secrets in a secret
manager and give each project service only the access it needs.
