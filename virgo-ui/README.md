# Virgo UI

## Run the Hotel Management workspace locally

Use Node 24, matching CI. From this directory, run `npm ci` to install the
committed lockfile and then `npm run dev`.
The command starts FastAPI from the backend virtual environment when port 8000
is free, waits for the session endpoint, and serves Vite at http://localhost:5713/.
It reuses an existing FastAPI process when one is already running and restarts
the API if its listener goes away during development.
Set up PostgreSQL with pgvector and configure the backend credentials in backend/.env.
