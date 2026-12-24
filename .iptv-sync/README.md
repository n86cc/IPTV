# IPTV sync

`.github/workflows/iptv-sync.yml` kører `sync.py --in-place --check-links` hver dag kl. 02:00 UTC
(03:00 dansk vintertid, 04:00 sommertid). Du kan også starte det manuelt under Actions.

## Kilder og format
- `iptv-org-dansk-all.m3u` kommer fra iptv-org `countries/dk.m3u`. Alle kanaler ligger i gruppen "Danske kanaler", og filens linjeskift bevares.
- `iptv-org-index-all.m3u` kommer fra iptv-org `index.m3u`. Hver kanal vises kun én gang i sin første kategori. Basefilen gemmer hovedgruppen og alle kategorier
  (`;` splittes, "Undefined" bliver til "General"). Headeren med x-tvg-url bevares.
- `sport.m3u` er foreningsmængden af `categories/sports.m3u` og alle kanaler i `index.m3u`, der har "Sports"
  blandt kategorierne. Dubletter fjernes efter URL. Ekstra kanaler indsættes efter den nærmeste foregående fælles kanal i indeksrækkefølgen.
  group-title fjernes, og `group-title="Sport"` sættes lige efter `#EXTINF:-1`. Filen har LF-linjeskift.
- Gruppenavnene står i `TARGETS` i `sync.py` (`"main"`). Indtil 28-10-2026 hed hovedgruppen "All" i både den danske
  og den store liste, så de to grupper ikke kunne skelnes i Kodi. Det gamle navn "All" læses stadig som hovedgruppen
  (`LEGACY_MAIN`), og basefilen bruger det nye navn.

## Opdatering
- URLer, navne, logoer og user-agents følger upstream, og nye kanaler tilføjes.
- Dine egne rettelser bevares. `state/<liste>.base` indeholder den rene upstream-version, så felter du selv
  har ændret (navn, kategori, URL ...), kanaler du selv har tilføjet, og kanaler du har slettet, bliver respekteret.
- Kanaler, som iptv-org har fjernet, beholdes, så længe streamen virker. De gennemgår samme link-tjek som alle andre.

## Logoer (`logo-overrides.json`)
- Kanaler uden logo hos iptv-org får et logo fra `.iptv-sync/logo-overrides.json`. Nøglen er det fulde tvg-id med feed
  (fx `Diema.bg@SD`): `{"logo": URL, "source": "...", "replaces": [døde URLer]}`.
- Logoet bruges **kun**, når kanalens `tvg-logo` er tom eller er en af URLerne i `replaces` (kendt død: 404/410 eller fjernet hos imgur).
  Det gælder upstream, din liste, base og hidden, så det overlever natkørslen og ikke ses som din egen rettelse.
  Når iptv-org selv får et logo, bruges det automatisk. Et logo, du selv har sat, røres aldrig.
- Kilder i prioriteret rækkefølge: iptv-org-databasen (logos.json), tv-logo/tv-logos, Wikimedia/Wikipedia (SVG som PNG-thumbnail)
  og kanalens officielle side. Alle URLer er tjekket (HTTP 200, billed-content-type, kan åbnes som billede) 28-10-2026.
- Efter en ændring i json-filen: `python3 .iptv-sync/sync.py --logos-only` retter kun logoerne i listerne og state-filerne
  (intet netværk, intet andet ændres). Ellers sker det ved næste natkørsel.

## Tjek af døde links (alle kanaler i alle tre lister)
- Hver URL tjekkes kun én gang pr. nat, også selvom den står i flere lister. Tjekket er en GET, der læser de første 512 bytes.
  Det bruger kanalens egen `http-user-agent`/`http-referrer` (EXTINF-attributter eller `#EXTVLCOPT`) og ellers en
  Chrome-UA. Redirects følges op til 5 gange. Der køres 128 tjek parallelt med højst 12 pr. host, timeout er 10 s, og hele tjekket har et budget på 30 min.
- **Levende:** HTTP-status under 400 med brugbart svar samt 401, 403 og 451. Det betyder typisk geo- eller tokenspærring,
  og kanalen virker ofte i din egen afspiller.
- **Usikker:** 429, tomme svar, HTML, .m3u8 uden #EXTM3U, URLer der ikke er http(s), og URLer der ikke nås inden for tidsbudgettet. Tælleren ændres ikke.
- **Død:** 404, 410, andre 4xx, 5xx, timeout og forbindelses- eller DNS-fejl. Den samme nat prøves en død URL igen
  2 gange (efter 5 s og efter 20 s, med 15 s timeout).
- `state/health.json` tæller for hver URL, hvor mange nætter i træk den har fejlet. En kanal **udelades først efter
  2 fejlede nætter i træk**. Når URLen virker igen, nulstilles tælleren.
  Datoer gemmes i `last_failed` efter dansk kalender. Ældre tællere uden dato videreføres ved første fejl.
  Flere fejl samme dag tæller kun én gang. En ny fejl efter en pause starter en ny serie.
  En allerede skjult URL forbliver skjult indtil et positivt svar. Uden `--check-links` bevares status.
  Ved `--only` ryddes der ikke op i andre listers URL'er.
- Udeladte kanaler gemmes i `state/<liste>.hidden` med dine rettelser og tjekkes igen hver nat. De tæller
  ikke som slettet af dig. De **kommer automatisk tilbage**, når streamen svarer igen (og kanalen stadig findes upstream
  eller er din egen). En udeladt kanal, der tidligere fandtes upstream og nu er fjernet derfra, glemmes efter 14 fejlede nætter.
- `report.json` viser nattens tal: antal fra upstream, udeladt som død, endeligt antal, køretid og ændringer.
- Workflowet gemmer også rapporten som `sync-report` i syv dage, selv når ingen liste eller tilstandsfil ændres.
- `seed/` bruges én gang til at sætte tidligere tabte kanaler (fx AXN Asia Malaysia) ind igen, hvis de virker.
  Mappen slettes efter brug.

## EPG-guide (guide.xml.gz)
- `.github/workflows/epg-guide.yml` kører `build_guide.py` hver 4. time (kl. xx:20 UTC) og kan også startes manuelt.
  Den kører så tit, fordi Pluto- og Samsung-guiderne kun dækker ca. 12-18 timer frem.
- Guiden ligger på branchen `epg` som eneste commit (den force-pushes, så repoet ikke vokser med 12 MB pr. kørsel):
  **https://raw.githubusercontent.com/n86cc/IPTV/epg/guide.xml.gz**. Tallene står i `guide-report.json` samme sted.
- Brug URLen som `epgUrl` i alle tre IPTV Simple-instanser i Kodi. Listerne og deres `x-tvg-url`-header ændres **ikke**.
- Kilderne omfatter Pluto, Samsung, Roku og Plex fra i.mjh.nz, epgshare01 (DK1, UK1, DE1, US2,
  US_SPORTS1 og ALL_SOURCES1) samt den valgfrie iptv-org-grabber i workflowet.
- Workflowet udvælger aktive feeds fra `grab.channels.xml` med `--prepare-grab`.
  Skjulte kanalers definitioner gemmes til senere brug.
- Først matches platformens stream-ID for Pluto, Samsung og Roku. Derefter matches hele tvg-id'et
  med feed på tværs af ID-kilderne. Entydige normaliserede ID'er og navne bruges som reserve.
  Forskellige kendte feeds blandes ikke. Tvetydige kanaler kan mangle programdata.
- Fire kilder kan hentes parallelt. Ved genbrug af en lokal cache sendes ETag, hvis kilden leverer det.
  Fejl på enkelte kilder vises i `source_errors`. Grabberen afleverer først XML efter fuldført kørsel.
- Kun programmer, som overlapper tidsrummet fra ét døgn tilbage til ét døgn frem, medtages.
  Dubletter med samme kanal, start, stop og titel samles. Den mest fyldige kopi beholdes.
  Rapportens dagsopgørelse bruger Europe/Copenhagen.
- Ved færre end 20.000 programmer bevares den eksisterende guide og rapport. GitHub Actions
  bygger guiden med læseadgang og publicerer den i et separat job med skriveadgang.
