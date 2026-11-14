# Pemilihan Algoritma Pencarian Rute

Dokumen ini menjelaskan alasan `build_db.py` memakai algoritma Dijkstra (dalam bentuk *reverse single-source*) untuk menghitung rute evakuasi, dan membandingkannya dengan algoritma pencarian jalur lain. Angka mengacu pada **DB versi 2026.10.18**. Cara pakai Dijkstra di engine dijelaskan di [arsitektur.md](arsitektur.md) dan [metodologi_pembuatan_db.md](metodologi_pembuatan_db.md) §5.6.

---

## 1. Masalah yang harus diselesaikan

Rute evakuasi dihitung sekali saat build, lalu disimpan di HP. Aplikasi tidak menjalankan algoritma graf; ia hanya membaca tabel. Jadi algoritma hanya berjalan di komputer pembangun DB, tetapi hasilnya harus benar untuk setiap simpang.

| Ukuran masalah | Nilai |
|---|---|
| Simpul graf jalan | 31.813 |
| Ruas jalan (tak berarah) | 39.216 |
| Simpul asal (zona merah) | 11.418 |
| Tujuan tetap | 244 TES + 22 TEA = 266 fasilitas |
| Bentuk pertanyaan | **Banyak asal → satu tujuan**, diulang untuk setiap tujuan |

### Syarat algoritma

1. **Optimal.** Rute yang dihasilkan harus benar-benar berbiaya terkecil, bukan perkiraan, karena dipakai untuk keselamatan.
2. **Mendukung biaya berarah.** Biaya ruas bergantung arah gerak: ruas yang mendekati pantai dikenai penalti, ruas yang sama dilalui menjauhi pantai tidak ([build_db.py:476-480](../build_db.py#L476-L480)).
3. **Efisien untuk banyak asal ke satu tujuan.** Hasilnya harus bisa langsung disimpan sebagai tabel "simpul berikutnya" (`tb_tes_next`, `tb_tea_next`, `tb_safe_next_v2`).
4. **Deterministik dan cukup cepat.** Input yang sama harus memberi DB yang sama (prinsip satu label versi untuk satu isi DB), dan build harus bisa diulang setiap kali data atau aturan BPBD berubah.

---

## 2. Sifat biaya ruas

Biaya ruas berarah dihitung di [build_db.py:477-480](../build_db.py#L477-L480):

```
biaya = waktu_tempuh
        × 50   bila ruas mendekati pantai lebih dari 50 m
        × 0,8  bila ruas mengikuti jalur evakuasi resmi BPBD
        + 10 m per meter mendekati pantai
```

Untuk graf cadangan, ruas jembatan ≥ 20 m dikali 20 ([build_db.py:487](../build_db.py#L487)).

Semua komponennya **tidak negatif**: waktu tempuh ≥ 0, semua pengali positif, dan penalti pantai memakai `max(..., 0)`. Ini satu-satunya syarat Dijkstra, sehingga Dijkstra dijamin memberi rute optimal pada graf ini.

---

## 3. Perbandingan algoritma

| Algoritma | Jenis pertanyaan | Bobot ruas | Hasil optimal | Biaya komputasi untuk masalah ini | Kesesuaian |
|---|---|---|---|---|---|
| **BFS** (*Breadth-First Search*) | Satu asal → semua | Tidak (hanya jumlah langkah) | Hanya bila semua ruas sama panjang | Murah | **Tidak sesuai.** Ruas 5 m dan 500 m dianggap sama |
| **Best-First Search** (rakus) | Satu asal → satu tujuan | Ya | **Tidak dijamin** | Murah | **Tidak sesuai.** Cepat, tetapi bisa memilih rute yang lebih buruk |
| **A\*** | Satu asal → satu tujuan | Ya, tidak negatif | Ya, bila heuristiknya *admissible* | Satu pencarian per pasangan asal–tujuan | **Kurang sesuai.** Butuh puluhan ribu pencarian terpisah dan tidak menghasilkan pohon "simpul berikutnya" |
| **Dijkstra** | Satu asal → semua (atau semua → satu bila grafnya dibalik) | Ya, tidak negatif | **Ya** | 266 pencarian, satu per fasilitas | **Sesuai** |
| **Bellman-Ford** | Satu asal → semua | Ya, boleh negatif | Ya | Jauh lebih lambat (sebanding simpul × ruas per pencarian) | **Tidak perlu.** Keunggulannya (bobot negatif) tidak dibutuhkan |
| **Floyd-Warshall** | Semua → semua | Ya | Ya | ±1 miliar pasangan; tabel jaraknya saja ±8 GB | **Tidak sesuai.** Menghitung pasangan yang tidak dibutuhkan |
| **Johnson** | Semua → semua (graf jarang) | Ya, boleh negatif | Ya | Dijkstra dari setiap simpul (31.813 kali) | **Tidak perlu.** Kita hanya butuh 266 tujuan |
| **Contraction Hierarchies** dan sejenisnya | Satu asal → satu tujuan, sangat banyak kueri | Ya | Ya | Butuh tahap persiapan graf yang rumit | **Tidak perlu.** Cocok untuk server peta yang melayani kueri terus-menerus; di sini HP tidak menghitung rute |

### Catatan per algoritma

- **BFS** cocok untuk graf tanpa bobot, seperti menghitung jumlah simpang yang dilewati. Graf jalan punya panjang ruas yang sangat beragam (0,5 m sampai 5,4 km), jadi BFS tidak bisa dipakai.
- **Best-First Search** memilih langkah yang tampak paling menjanjikan tanpa melihat ke belakang. Beberapa penelitian jalur evakuasi Padang terdahulu memakainya bersama Dijkstra (laporan akhir, rujukan [13]–[16]). Untuk rute keselamatan, risiko hasil yang tidak optimal tidak sepadan dengan kecepatannya.
- **A\*** adalah Dijkstra yang dipandu tebakan jarak ke tujuan. Ia unggul bila hanya butuh satu rute dari satu asal. Di sini setiap fasilitas membutuhkan rute dari ribuan asal sekaligus; reverse Dijkstra menyelesaikan semuanya dalam satu pencarian. Penalti pantai dan faktor jalur resmi 0,8 juga membuat heuristik *admissible* lebih sulit disusun (biaya ruas bisa lebih kecil dari waktu tempuh aslinya).
- **Floyd-Warshall** menghitung jarak antar semua pasangan simpul. Untuk 31.813 simpul, matriks jaraknya berisi 31.813² ≈ 1,01 miliar sel; dengan 8 byte per sel, ±8 GB hanya untuk jarak, belum termasuk tabel *predecessor*.

---

## 4. Kenapa Dijkstra, dalam bentuk *reverse single-source*

### 4.1 Arti namanya

- **Dijkstra**: memperluas pencarian dari simpul berbiaya terkecil lebih dulu, sehingga setiap simpul yang selesai diproses sudah pasti memiliki biaya terkecil.
- ***Single-source***: satu kali pencarian dari satu sumber memberi jalur terpendek ke **semua** simpul.
- ***Reverse***: semua ruas dibalik arahnya, lalu pencarian dimulai dari **tujuan**. Hasilnya adalah biaya dari **setiap simpul menuju tujuan** pada graf asli. Dalam literatur masalah ini disebut *single-destination shortest path*.

### 4.2 Keunggulan untuk proyek ini

1. **Satu pencarian per tujuan.** 266 pencarian (satu per fasilitas) menggantikan 11.418 pencarian (satu per simpang merah).
2. **Hasilnya langsung berbentuk tabel aplikasi.** *Predecessor* pada graf terbalik adalah "simpul berikutnya" pada rute asli ([build_db.py:482-483](../build_db.py#L482-L483)). Pohon ini disimpan langsung sebagai `tb_tes_next` dan `tb_tea_next`, dan aplikasi cukup menelusurinya dengan `WITH RECURSIVE`.
3. **Optimal.** Biaya ruas tidak negatif (§2), jadi rute yang dihasilkan pasti berbiaya terkecil menurut aturan yang dipakai.
4. **Aturan terpisah dari algoritma.** Aturan BPBD (pantai, jembatan, jalur resmi) masuk lewat biaya ruas. Bila aturan berubah, cukup biayanya yang diubah; algoritmanya tetap.
5. **Implementasi teruji.** Engine memakai `scipy.sparse.csgraph.dijkstra` pada matriks jarang (*sparse*), yang menerima banyak sumber dalam satu panggilan dan mengembalikan *predecessor*. Seluruh build, termasuk semua pencarian, selesai ±3 menit.
6. **Deterministik.** Input yang sama selalu memberi rute yang sama; build ulang 2026.10.18 menghasilkan SHA-256 yang identik (`173b8010…`).

### 4.3 Kenapa grafnya harus benar-benar dibalik

Bila biaya setiap ruas sama untuk kedua arah, Dijkstra biasa dari tujuan sudah cukup. Di Siaga Padang biaya bergantung arah: ruas U → V yang mendekati pantai lebih mahal daripada V → U. Bila graf tidak dibalik, engine menghitung biaya **dari** TES **ke** warga, sehingga penalti jatuh pada arah yang salah dan jalan menjauhi pantai justru dihukum. Karena itu matriks biaya disusun dengan posisi asal dan tujuan ditukar ([build_db.py:486-487](../build_db.py#L486-L487)).

---

## 5. Varian Dijkstra yang dipakai di engine

| Pemakaian | Varian | Kode | Tabel hasil |
|---|---|---|---|
| Rute ke setiap TES dan TEA | Reverse, satu sumber per fasilitas | `pohon_rute(node_unik)` [build_db.py:809](../build_db.py#L809) | `tb_routes`, `tb_tes_next`, `tb_tea_routes`, `tb_tea_next` |
| Pohon global ke batas zona hijau terdekat | Reverse, banyak sumber sekaligus (`min_only=True`): semua simpul zona hijau menjadi sumber, setiap simpul mendapat yang terdekat | [build_db.py:928](../build_db.py#L928) | `tb_safe_routes`, `tb_safe_next` |
| Memilih titik zona hijau tujuan per warga | **Maju** dari setiap simpul merah, karena tujuannya (titik terdalam yang sempat) berbeda untuk tiap warga | [build_db.py:993](../build_db.py#L993) | `tb_safe_routes_v2` |
| Rantai ke titik zona hijau terpilih | Reverse, satu sumber per titik tujuan (`kelompok`) | [build_db.py:1016](../build_db.py#L1016) | `tb_safe_next_v2` |

Setiap varian dijalankan pada dua graf: graf utama tanpa jembatan ≥ 20 m, lalu graf cadangan dengan jembatan berpenalti ×20 bila tujuan tidak terjangkau tanpa jembatan.

---

## 6. Batasan

- **Satu orang, jalan kosong.** Dijkstra mencari rute terbaik untuk satu orang yang berjalan sendirian. Ia tidak memperhitungkan kepadatan saat ribuan orang bergerak bersamaan.
- **Penumpukan di tujuan** ditangani terpisah oleh program linear di `tb_route_shares`, yang membagi warga ke beberapa TES sesuai daya tampung ([kontrak_porsi_tujuan.md](kontrak_porsi_tujuan.md)).
- **Kemacetan di jalan dan antrean tangga** belum dimodelkan ([metodologi_pembuatan_db.md](metodologi_pembuatan_db.md) §8.1). Bila kelak dimodelkan, biaya ruas menjadi bergantung pada jumlah orang, dan dibutuhkan model alokasi lalu lintas (misalnya *dynamic traffic assignment*), bukan sekadar algoritma jalur terpendek.
- **Optimal menurut biaya, bukan menurut waktu.** Rute terpilih adalah yang biayanya terkecil setelah penalti, jadi bisa sedikit lebih lambat dari rute tercepat murni. Waktu tempuh yang disimpan tetap dihitung dari panjang jalan asli.
