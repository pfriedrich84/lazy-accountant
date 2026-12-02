# XML-E-Rechnungen: technische Prüfung ohne Rechnungsimport

Ein XML-Anhang ist nicht automatisch ein CAMT-Bankauszug. Der gemeinsame Upload-/IMAP-/MCP-Prüfpfad erkennt nach erfolgreichem ClamAV-Scan diese exakten Wurzelelement-/Namespace-Paare:

| Wurzelelement | Namespace | Formatkennung |
| --- | --- | --- |
| `Invoice` | `urn:oasis:names:specification:ubl:schema:xsd:Invoice-2` | `ubl_invoice` |
| `CreditNote` | `urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2` | `ubl_credit_note` |
| `CrossIndustryInvoice` | `urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100` | `cii_invoice` |

Die Prüfung läuft wie die CAMT-Prüfung in einem ressourcenbegrenzten Unterprozess. `defusedxml` liest das vollständige XML mit verbotenen DTDs, Entitäten und externen Referenzen. Ein Dateiname, MIME-Mailheader oder bekannt aussehender Namespace allein reicht nicht: Das gesamte XML muss wohlgeformt sein und das Wurzelelement passen. Unbekannte XML-Formate, nicht unterstützte CAMT-Versionen und beschädigte/unsichere XML bleiben gesperrt.

## Was erfolgreich geprüft bedeutet

Nach erfolgreicher Malware-, Integritäts- und XML-Strukturprüfung:

- `security_status=clean` und `scanned_sha256` beziehen sich auf die unveränderten Originalbytes.
- Originaldownload und `read_document` sind zugänglich. XML wird als Download/Text behandelt, nicht als HTML ausgeführt; ein Seitenbild gibt es nicht.
- `parser_result` enthält nur `format`, `namespace`, `root`, `validation=well_formed_xml_only`, `processing_supported=false` und einen ausdrücklichen Grenzhinweis.
- **Keine** XSD-, EN16931-, Profil-, Signatur-, Betrags- oder steuerliche Validierung. Auch ein inhaltlich unvollständiger Container kann technisch wohlgeformt sein.
- Keine Übernahme von Rechnungsnummer, Parteien, Summen, Steuern, Zeitraum oder Bankdaten. Kein automatischer fachlicher Freigabestatus, keine zweite Forderung, keine Zahlung und keine Bankbewegung.
- Die Dokumentart bleibt ungeklärt, statt automatisch `bank_camt` zu werden. Die Ergebnisübernahme lehnt eine CAMT-Klassifikation für diese XML ab. Bestehende Regeln, die für bestimmte Dokumentarten ein PDF verlangen, bleiben unverändert.

Kommt die XML zusammen mit einem Rechnungs-PDF, bleiben beide Originale samt eigener Prüfsumme und Herkunft erhalten. Gleiche Mailherkunft beweist keine Inhaltsidentität. Eine Verknüpfung oder fachliche Dublettenentscheidung bleibt ein eigener beleggebundener Schritt; keine automatische Zusammenführung oder Ausschlussentscheidung.

## Bereits gesperrte Anhänge

Diese Codeänderung setzt keine gespeicherten Sicherheitszustände zurück und verändert keine produktiven Dateien oder Snapshots. Nach einem gesondert autorisierten Deployment kann für den bestehenden Anhang einmal regulär `rescan_document` angestoßen und bis zum tatsächlichen Abschluss geprüft werden. Bis dahin bleibt die alte Sperre bestehen. Der erneute Prüfpfad verwendet dieselbe Dokument-ID, Originalprüfsumme und Herkunft; ein neuer Import oder ein manuelles Setzen auf `clean` ist nicht erforderlich und nicht zulässig.

Die Regression prüft die drei Container mit simuliertem Scanner und echtem Parser-Unterprozess, Text-/Originalzugriff, CAMT-Abgrenzung, defekte/unbekannte XML, DTD-/Entity-Sperren, Scannerfehler/Funde sowie einen IMAP-PDF-/XML-Begleitfall mit erneuter Prüfung und Reimport ohne Duplikate. Eine konkrete produktive Datei und echte ClamAV-Kompatibilität bleiben eine gesonderte Live-Abnahme.
