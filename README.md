# IPTV

Tre M3U-lister fra iptv-org med fælles XMLTV-programguide til Kodi.

| Liste | URL til afspilleren |
| --- | --- |
| Danske kanaler | https://raw.githubusercontent.com/n86cc/IPTV/main/iptv-org-dansk-all.m3u |
| Alle kanaler, én kategori pr. kanal | https://raw.githubusercontent.com/n86cc/IPTV/main/iptv-org-index-all.m3u |
| Sport | https://raw.githubusercontent.com/n86cc/IPTV/main/sport.m3u |
| Fælles EPG | https://raw.githubusercontent.com/n86cc/IPTV/epg/guide.xml.gz |

## Kodi

Opret en instans af IPTV Simple Client for hver ønsket liste. Vælg ekstern M3U-adresse,
indsæt listens URL og angiv den fælles EPG-adresse under XMLTV i hver instans.

GitHub Actions opdaterer listerne dagligt kl. 02.00 UTC og bygger guiden hver fjerde time.
En stream skjules efter fejl to dage i træk og vises igen, når den svarer positivt.
Usikre svar ændrer ikke tælleren.

## Lokal brug

Kør kommandoerne fra projektets rod med Python 3.12 og systemets tidszonedata.
Der skal ikke installeres Python-pakker.

```bash
# Test uden netværk eller ændringer i playlister
python3 -B -m unittest discover -s .iptv-sync -v

# Hent upstream og skriv en prøve i .iptv-sync/out/
python3 .iptv-sync/sync.py --repo-dir .

# Byg en lokal guide og rapport
python3 .iptv-sync/build_guide.py --report guide-report.json
```

Redigér kanalnavne, kategorier og adresser i de enkelte M3U-filer.
Bevar basefilerne, så synkroniseringen kan genkende dine ændringer.
Brug `--in-place --check-links` til en fuld opdatering af lister og tilstandsfiler.
`--pure` er forbeholdt separat output.

Se [driftsvejledningen](.iptv-sync/README.md) for logoer, linkkontrol, EPG-match og rapporter.
