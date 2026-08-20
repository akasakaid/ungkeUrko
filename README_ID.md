# UngkeUrko

Script bot main catur otomatis buat miniap urko. Disini menggunakan stockfish sebagai engine untuk menentukan next move, bisa lihat di [Mekanisme menentukan langkah selanjutnya](#mekanisme-menentukan-langkah-catur-selanjutnya)

## Cara menggunakan

### Kebutuhan

- python (test di 3.12)
- git
- stockfish (optional, hanya jika STOCKFISH_LOCAL=true)

### Mekanisme menentukan langkah catur selanjutnya

![mekanisme](next_move_system.svg)

### Cara install Stockfish

Jika kamu ingin menggunakan **Stockfish** lokal, kamu harus mengaktifkan fiturnya di .env STOCKFISH_LOCAL=true dan menginstall **Stockfish**. Berikut cara installnya:

#### Windows

1. Download `stockfish-windows-x86-64-avx2.zip` dari
   <https://stockfishchess.org/download/>. Varian `avx2` cocok untuk hampir
   semua CPU buatan ~2014 ke atas; CPU yang jauh lebih lama perlu varian
   `modern`/`legacy` (varian yang salah langsung crash dengan "illegal
   instruction").
2. Ekstrak zip-nya — dapat file `stockfish-windows-x86-64-avx2.exe`. Tidak
   ada langkah pasang lain.
3. Taruh file itu
   di dalam folder project, **atau** arahkan `STOCKFISH_PATH` ke path
   lengkapnya.

#### Linux

Jalankan perintah berikut

```bash
# Debian/Ubuntu
sudo apt install stockfish
# Fedora
dnf install stockfish
# Arch
pacman -S stockfish
```

ini menaruh `stockfish` di `PATH`, yang otomatis terdeteksi script bot — tidak
perlu `STOCKFISH_PATH`. Untuk build manual dari
<https://stockfishchess.org/download/>, beri izin eksekusi pada binary lalu
arahkan `STOCKFISH_PATH` ke sana.

#### Termux (Android)


```bash
pkg install stockfish
```

Paket Termux dikompilasi untuk ARM64 (NNUE net sudah termasuk) dan otomatis
ada di `PATH`, jadi ikut terdeteksi otomatis. `.exe` Windows dan build Linux
x86_64 **tidak** bisa jalan di Android — arsitektur CPU-nya berbeda.

#### Catatan lagi

Apa pun OS-nya, bot mencari binary dengan urutan: `STOCKFISH_PATH` →
`stockfish/stockfish/stockfish-windows-x86-64-avx2.exe` → `stockfish` di
`PATH`. Kalau tidak ada binary yang ditemukan — atau gagal di tengah game —
bot otomatis fallback ke round-robin online, jadi tidak ada yang rusak saat
Stockfish masih dalam proses disiapkan.

Kalau satu provider gagal (kena limit, timeout, dll.), langkah itu otomatis
dicoba ke provider berikutnya. Setiap provider hanya diberi 2 percobaan supaya
provider yang bermasalah cepat digantikan.

### Install Script Bot

```bash
git clone https://github.com/akasakaid/ungkeurko.git
cd ungkeurko
python -m pip install -r requirements.txt
cp .env.example .env
python play_chess.py
```

### Konfigurasi

Buat file bernama `data.txt`, file ini berfungsi menyimpan query string/ initdata akun. satu line untuk satu akun.

Contoh :

```
query_id=AA...&user=%7B%22id%22%3A123456789...%7D&auth_date=...&hash=...
query_id=BB...&user=%7B%22id%22%3A987654321...%7D&auth_date=...&hash=...
```

---
Buat file bernama `proxies.txt`, file ini menyimpan string proxy jika kamu ingin menggunakan proxy, tapi **saya sangat menyarankan** menggunakan proxy agar tidak terkena limitasi dari server miniapp maupun server cloud engine (jika kamu menggunakannya)

Contoh format :

```
http://user:password@ip_proxy:port
http://admin:admin@127.0.0.1:6969
http://192.168.69.1:9090
```

---

Konfigurasi file `.env`

```
# Nominal bet, kamu bisa mengeceknya di miniapp langsung nominal-nominal bet yang ada

BET=2000

# Jumlah partida per akun. 0 = main terus sampai gold < nominal bet berikutnya.
PLAY_PER_ACCOUNT=1

# WORKERS=3 berarti maksimal tiga game aktif secara bersamaan di seluruh akun.
# Semua account task dapat berjalan, tetapi masing-masing game menunggu slot semaphore.
WORKERS=3

# Utamakan binary Stockfish lokal (tanpa limit, tanpa jaringan). Fallback ke
# engine online bila binary hilang atau gagal saat dijalankan.
STOCKFISH_LOCAL=false

# Path eksplisit ke binary Stockfish. Kalau kosong, lokasi bundled
# stockfish/stockfish/ dan PATH yang dicari.
# STOCKFISH_PATH=D:\projects\ungkeurko\stockfish\stockfish-windows-x86-64-avx2.exe
```

## Komunitas

Jika kamu ada pertanyaan bisa join di [https://t.me/sdsproject](https://t.me/sdsproject)


## Peringatan

- jangan commit data.txt
- jangan membagikan isinya
- gunakan proxy yang dipercaya
- proxy dengan username/password juga merupakan credential sensitif
- repository sudah meng-ignore file credential melalui .gitignore

## Terima kasih