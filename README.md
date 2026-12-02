# NSS SR MCP

Lokálny doplnok LAWOSS pre Najvyšší správny súd SR. Cez MCP ponúka vyhľadávanie rozhodnutí a čítanie ich textu. Číta verejný portál NSS SR cez HTTPS a beží cez štandardný vstup a výstup. Prihlasovanie ani API kľúč sa nevyžadujú.

Vydanie obsahuje samostatné spustiteľné súbory pre macOS arm64 a Windows x64 a arm64. LAWOSS pri prvom spustení získa súbor z pripnutého vydania a overí SHA-256. Ďalšie spustenia použijú lokálnu kópiu. Výsledky vyhľadávania a výňatky sa krátkodobo ukladajú do lokálnej medzipamäte.

Táto distribučná edícia obsahuje server NSS SR a potrebné spoločné moduly z Gravity. `source-revision.txt` identifikuje zdrojovú revíziu a `source-sha256.json` uvádza odtlačky prevzatých súborov. Zmeny konektora sa robia v Gravity.

Použitý kód je pod [licenciou MIT](LICENSE). Licencie knižníc sú súčasťou každého vydania.
