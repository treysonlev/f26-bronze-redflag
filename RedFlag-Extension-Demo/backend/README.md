# Backend Setup for Demo

## One-command local demo setup

Run `start_demo.py` with the path to the script from your current directory
(or its absolute path). For example, from the repository root:

```sh
python RedFlag-Extension-Demo/backend/start_demo.py
```

Use `python3` instead of `python` on systems where that is the Python 3 command.
The launcher finds project files relative to itself, so the shell does not need
to be in the backend folder.

The launcher checks Python, Docker, the Docker engine, and Docker Compose; creates
the Docker and backend `.env` files from their examples when missing; prompts for
an LLM API key if the backend file still has the example value; creates
`backend/.venv`; installs backend dependencies; starts PostgreSQL; and runs the
Flask backend in the foreground after confirming its status endpoint responds.
Docker must be installed and running; the launcher cannot install Docker or start
Docker Desktop for you.

Before starting Flask, the launcher checks the database's RedFlag cache tables,
columns, indexes, constraints, and known legacy demo tables. A new empty database
is valid. If it finds an outdated schema, it lists the affected tables and asks
before dropping them. Confirming permanently deletes the rows in those tables;
declining leaves the database unchanged and cancels startup. The launcher checks
schema compatibility, not whether the cache contains any particular data rows.

It does not load the browser extension. Follow the printed instructions to load
`RedFlag-Extension-Demo` manually in Chrome. Press Ctrl+C to stop the backend;
the database container stays running. To stop it, run `docker compose down` from
the `docker` folder.

## Previous instructions for demo setup

0) Optional, only if you want the database:
    * from the repo's docker folder run: 'cp .env.example .env' then 'docker compose up -d'. 
    * The backend still runs w/o it, it just cannot save claims w/o it.
1) Make sure you are in the backend directory
2) Install Dependencies, run python -m pip install -r requirements.txt
2b) If it says that pip is not recognized, set up a virtual environment or set the interpreter, I do not understand
why it does this.
3) Start the Flask server, python app.py, you can verify it it is running, check at http://127.0.0.1:5000, the page should
display: "RedFlag backend is running!", if it doesn't, it's not running.
4) Make sure the server keeps running, as for now, the backend only runs locally until we find a hosted backend
5) Happy running the backend

## Database cache tables

When started with `python app.py`, the backend initializes the analysis cache:

- `claims` stores each flagged phrase.
- `sources` stores one JSON source per row. Each row has its own generated ID
  and a `claim_id` foreign key, so a claim can have multiple sources. Deleting
  a claim also deletes its sources.

# llm.py

This is a script that simply has 2 functions, get_client() and chat()
- get_client() will simply connect to the API endpoint
- chat() is an abstraction of making a prompt to the API.
- We'll be able to just put prompts into the chat() function inside our backend and it'll spit back out a response

## Testing llm.py
- make sure you have your .env set up, refer to .env.example
- Run the following command and replace Say hi with whatever you want
- python -c "import llm; print(llm.chat('Say hi'))"

## Testing llm backend integration
- Follow the setup instructions to start up the python server
- The function uses HTTP POST requests, so you'll need to use something that supports that, like curl
- You can run this curl command in the terminal, feel free to change the  content of the prompt to test. Note that if the output is too large it'll hit the token limit set by llm.py
- curl -X POST http://127.0.0.1:5000/llm_test -H "Content-Type: application/json" -d '{"prompt":"Tell me a funny joke"}'
- The frontend should be using HTTP POST requests for the api