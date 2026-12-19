# Instructions for Running Locally

Run all commands from the project directory (.../RegistrationFinder).

## Setting up the local environment

### Step 1. Create virtual environment

Open a terminal and run the following command.

```powershell
python -m venv .venv
```

### Step 2. Open virtual environment

For **Linux**, run the following in a bash terminal.

```bash
source .venv/bin/activate
```

For **Windows**, run the following in PowerShell.

```powershell
.venv\Scripts\Activate.ps1
```

### Step 3. Install dependencies located in requirements.txt

Run two commands to install both general dependencies and dependencies specifically for the development environment.

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

For more details about using venv, [click here](https://docs.python.org/3/library/venv.html#how-venvs-work).

### Step 4. Configure GOOGLE_MAPS_API_KEY as an environment variable

- Create a local file called `.env` in the main directory.
- Set `GOOGLE_MAPS_API_KEY` to your API key value. For example: `GOOGLE_MAPS_API_KEY=your_api_key_here`

## Running the website locally

### Run with Flask

```bash
flask --app app run
```

### Run with Gunicorn (Linux Only)

```bash
gunicorn --bind 0.0.0.0:8080 wsgi:app
```

## Running tests

### Run all tests

```bash
python -m unittest discover tests
```

### Run unit tests only

```bash
python -m unittest tests/test_unit.py
```

### Run integration tests only

```bash
python -m unittest tests/test_integration.py
```

## Cleaning up git branches

After deleting a branch (after it has been successfully merged, for example), 
it can be helpful to remove the merged repository from remote and local git branches. 
This is because the remote will no longer connect since the branch has 
been deleted from GitHub. I like to also remove it locally so that my local branches 
are identical to the remote branches.  

1. Delete the desired branch on GitHub
2. To remove the branch from the remote, run `git fetch --prune`
3. To delete the branch locally, run `git branch -d your_branch_name_here`  

**Note**: After merging a branch on GitHub into the main branch, you must pull changes into the main branch locally before you can delete the merged branch locally. For example:

```bash
git switch main
git pull origin main
```

**DO NOT delete the main branch from GitHub**.   
Other branches with new commits/features that you would like the app to use 
should be merged to main whenever possible.
Merge conflicts can be dealt with if they occur, but they are best avoided.

## Updating dependencies

Activate a virtual environment using the Python version in [`.python-version`](.python-version) and install `pip-tools` if needed with `python -m pip install pip-tools`.

By default, `pip-compile` reuses existing pins in the generated `.txt` files when they still satisfy the input requirements. Use `--upgrade` to look for the latest compatible versions of direct and transitive dependencies. Pins you set in `requirements.in` or `requirements-dev.in` still apply.

Compile `requirements.in` first because `requirements-dev.in` uses the generated `requirements.txt` to constrain shared dependencies.

```bash
pip-compile --upgrade requirements.in
pip-compile --upgrade requirements-dev.in
```

Create and activate a fresh virtual environment, then [install both generated requirements files](#step-3-install-dependencies-located-in-requirementstxt). Run [all tests](#run-all-tests) to check that the program still works.

The development dependencies include two tools for checking the active environment.

- Run `pip-audit` to check installed packages for known vulnerabilities.
- Run `pipdeptree` to show installed packages as a dependency tree, with required and installed versions.
