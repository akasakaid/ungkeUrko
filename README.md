# UngkeUrko

An automatic chess bot script for the Urko mini-app. It uses Stockfish as the engine to determine the next move; see [How the bot determines the next chess move](#how-the-bot-determines-the-next-chess-move).

## How to use

### Requirements

- Python (tested with 3.12)
- Git
- Stockfish (optional, only when `STOCKFISH_LOCAL=true`)

### How the bot determines the next chess move

![Move-selection mechanism](next_move_system.svg)

### How to install Stockfish

If you want to use **local Stockfish**, you must enable the feature in `.env`
with `STOCKFISH_LOCAL=true` and install **Stockfish**. The installation steps
are below.

#### Windows

1. Download `stockfish-windows-x86-64-avx2.zip` from
   <https://stockfishchess.org/download/>. The `avx2` variant is suitable for
   almost all CPUs manufactured from around 2014 onward; much older CPUs need
   the `modern`/`legacy` variant (using the wrong variant will immediately
   crash with an "illegal instruction" error).
2. Extract the zip file to obtain `stockfish-windows-x86-64-avx2.exe`. No
   further installation is required.
3. Place the file inside the project folder, **or** set `STOCKFISH_PATH` to its
   full path.

#### Linux

Run one of the following commands:

```bash
# Debian/Ubuntu
sudo apt install stockfish
# Fedora
dnf install stockfish
# Arch
pacman -S stockfish
```

This places `stockfish` on `PATH`, where the bot detects it automatically, so
`STOCKFISH_PATH` is not required. For a manual build from
<https://stockfishchess.org/download/>, make the binary executable and set
`STOCKFISH_PATH` to its location.

#### Termux (Android)

```bash
pkg install stockfish
```

The Termux package is compiled for ARM64 (the NNUE net is included) and is
placed on `PATH`, so it is detected automatically. Windows `.exe` files and
x86_64 Linux builds do **not** run on Android because they target a different
CPU architecture.

#### Additional notes

Regardless of the operating system, the bot searches for the binary in this
order: `STOCKFISH_PATH` →
`stockfish/stockfish/stockfish-windows-x86-64-avx2.exe` → `stockfish` on
`PATH`. If no binary is found — or it fails during a game — the bot
automatically falls back to the online round-robin, so nothing breaks while
Stockfish is being set up.

If a provider fails (rate limit, timeout, etc.), the move is automatically
tried with the next provider. Each provider is given only two attempts so that
problematic providers are replaced quickly.

### Install the bot script

```bash
git clone https://github.com/akasakaid/ungkeurko.git
cd ungkeurko
python -m pip install -r requirements.txt
cp .env.example .env
python play_chess.py
```

### Configuration

Create a file named `data.txt`. This file stores the account query string /
initData, with one account per line.

Example:

```
query_id=AA...&user=%7B%22id%22%3A123456789...%7D&auth_date=...&hash=...
query_id=BB...&user=%7B%22id%22%3A987654321...%7D&auth_date=...&hash=...
```

---

Create a file named `proxies.txt`. This file stores proxy strings if you want
to use proxies, although **I strongly recommend** using a proxy to avoid rate
limits from the mini-app server or the cloud engine server (if you use one).

Example format:

```
http://user:password@ip_proxy:port
http://admin:admin@127.0.0.1:6969
http://192.168.69.1:9090
```

---

Configure the `.env` file:

```
# Bet amount. You can check the available bet amounts directly in the mini-app.

BET=2000

# Number of games per account. 0 = keep playing until gold < the next bet.
PLAY_PER_ACCOUNT=1

# WORKERS=3 means a maximum of three active games across all accounts.
# All account tasks can run, but each game waits for a semaphore slot.
WORKERS=3

# Prefer the local Stockfish binary (no limits, no network). Falls back to
# the online engines if the binary is missing or fails at runtime.
STOCKFISH_LOCAL=false

# Explicit path to the Stockfish binary. If empty, the bundled
# stockfish/stockfish/ location and PATH are searched.
# STOCKFISH_PATH=D:\projects\ungkeurko\stockfish\stockfish-windows-x86-64-avx2.exe
```

## Community

If you have any questions, you can join [https://t.me/sdsproject](https://t.me/sdsproject).


## Warning

- Do not commit `data.txt`.
- Do not share its contents.
- Use trusted proxies.
- Proxies with usernames/passwords are also sensitive credentials.
- The repository already ignores credential files through `.gitignore`.

## Thank you
