# PDF-Vorlagen (lokal, nicht im Repository)

Lege hier deine eigene ausfuellbare IHK-Wochenbericht-Vorlage (AcroForm-PDF) ab:

```text
templates/berichtsheft_vorlage.pdf
```

Alle `*.pdf`-Dateien werden ueber `.gitignore` automatisch ignoriert, damit persoenliche Daten (Name, Betrieb, Unterschriften) niemals versehentlich ins Repository gelangen.

Erwartete AcroForm-Feldnamen in der Vorlage:
- `Ausbildungswoche vom`
- `bis zum`
- `Ausbildungsjahr` (optional ueberschreibbar via `--ausbildungsjahr`)
- `Betriebliche Tätigkeiten` + `Stunden`
- `Unterweisungen, betrieblicher Unterricht, sonstige Schulungen` + `Stunden_1`
- `Themen des Berufsschulunterrichts` + `Stunden_2`
- `Datum Unterschrift Auszubildender`
