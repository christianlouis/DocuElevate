# Privacy policy – DocuElevate browser extension

*Last updated: 2 January 2027*

## English

The DocuElevate browser extension sends PDF files from your browser to **a DocuElevate server that you configure yourself**. These files can contain personal and financial data, for example bank statements or bills.

**What the extension handles**
- **PDF files you send** (by clicking, by shortcut, by right-click, or automatically for the sites you chose). They are downloaded with your browser session and uploaded only to your configured DocuElevate server.
- **Web pages you send with "Send whole page as PDF"**: a copy of that page as you see it (text, styles, images; without scripts and password fields) is uploaded only to your DocuElevate server, which turns it into a PDF. Only on your click.
- **Your DocuElevate address and API token.** Stored only in your browser's local extension storage on this computer. They are not synced and not sent anywhere except to your DocuElevate server as the `Authorization` header.
- **The web address of PDFs you sent and a SHA-256 fingerprint of their content** (last 500), stored locally so the same PDF is not sent twice.
- **A history of the last 50 sends** (time, file name, web address, result), stored locally and shown only in the extension's popup. "Clear history" deletes it.
- **Whether the current tab shows a PDF** (from its URL, a HEAD request, or its first 8 bytes), kept in memory for the browser session.
- **Missing documents** (only when you use "Fetch what is missing"): the names and last four digits of your accounts, the titles and senders of other missing documents, and the links to their pages come from your DocuElevate server. The account or document you are working on is kept until you close the browser. The page of the bank or sender is opened but not read, except for a PDF that the page built itself and you downloaded.
- **Finished downloads** (only if you turn on "Also send PDFs I download" or open a page under "Fetch what is missing"): their address, the page they came from, type and file name are checked to decide whether to send them. Nothing about other downloads is stored.
- **PDFs a page builds itself** (only while "Also send PDFs I download" is on, and only on the sites you allowed): kept in that page's memory for up to five minutes, because such a download cannot be loaded again. Only the ones you download are sent.

**What it does not do**
- It sends data only to the server you entered, not to anyone else. There is no analytics, tracking or advertising.
- It does not read the content of web pages in the background. Only when you choose "Send whole page as PDF" does it run a one-time script in that tab to copy the page. The only other script is the one that keeps PDFs a page builds itself, described above.
- It does not sell or transfer data, and does not use it for anything other than sending your PDFs to your DocuElevate server.

**Limited Use**
The use of information received from Google APIs will adhere to the [Chrome Web Store User Data Policy](https://developer.chrome.com/docs/webstore/program-policies/user-data-faq), including the Limited Use requirements. Data is used only to send your documents to your DocuElevate server, never for advertising or credit decisions. The extension gives its developer no access to it.

**Transfer and storage**
Documents and the token are sent over an encrypted connection (https). Plain http is accepted only for a server inside your own network, for example at home. The token is kept in Chrome's local extension storage, which other websites and extensions cannot read.

What happens to documents on your DocuElevate server is governed by that server's operator and privacy policy. The server app.docuelevate.org is run by the developer of this extension; its privacy policy is at https://www.docuelevate.org/privacy.

**Deleting data**: remove the extension, or clear its data under `chrome://extensions` → DocuElevate → Details → Site settings / clear storage.

**Contact**: support@docuelevate.org, or open an issue at https://github.com/christianlouis/DocuElevate/issues

## Deutsch

Die DocuElevate-Browser-Erweiterung sendet PDF-Dateien aus deinem Browser an **einen DocuElevate-Server, den du selbst einträgst**. Diese Dateien können persönliche und finanzielle Angaben enthalten, zum Beispiel Kontoauszüge oder Rechnungen.

**Was die Erweiterung verarbeitet**
- **PDFs, die du sendest** (per Klick, Tastenkürzel, Rechtsklick oder automatisch für die Seiten, die du ausgewählt hast). Sie werden mit deiner Browser-Anmeldung geladen und nur an deinen DocuElevate-Server hochgeladen.
- **Webseiten, die du mit „Ganze Seite als PDF senden“ schickst**: Eine Kopie der Seite, wie du sie siehst (Text, Gestaltung, Bilder; ohne Skripte und Passwortfelder), geht nur an deinen DocuElevate-Server, der ein PDF daraus macht. Nur auf deinen Klick.
- **Deine DocuElevate-Adresse und dein API-Token.** Nur lokal im Speicher der Erweiterung auf diesem Computer. Sie werden nicht synchronisiert und nur als `Authorization`-Header an deinen DocuElevate-Server geschickt.
- **Die Adresse gesendeter PDFs und ein SHA-256-Fingerabdruck ihres Inhalts** (die letzten 500), lokal gespeichert, damit dasselbe PDF nicht doppelt gesendet wird.
- **Ein Verlauf der letzten 50 Sendungen** (Zeit, Dateiname, Adresse, Ergebnis), lokal gespeichert und nur im Popup der Erweiterung angezeigt. „Verlauf löschen“ entfernt ihn.
- **Ob der aktuelle Tab ein PDF zeigt** (aus der Adresse, einer HEAD-Anfrage oder den ersten 8 Bytes), nur für die laufende Browser-Sitzung.
- **Fehlende Unterlagen** (nur wenn du „Fehlendes holen“ benutzt): Namen und letzte vier Ziffern deiner Konten, Titel und Absender anderer fehlender Unterlagen und die Links zu ihren Seiten kommen von deinem DocuElevate-Server. Das Konto oder die Unterlage, an der du gerade arbeitest, bleibt gespeichert, bis du den Browser schließt. Die Seite der Bank oder des Absenders wird geöffnet, aber nicht gelesen, außer einem PDF, das die Seite selbst erzeugt hat und das du heruntergeladen hast.
- **Abgeschlossene Downloads** (nur wenn du „Auch heruntergeladene PDFs senden“ einschaltest oder unter „Fehlendes holen“ eine Seite öffnest): Adresse, Herkunftsseite, Typ und Dateiname werden geprüft, um zu entscheiden, ob gesendet wird. Über andere Downloads wird nichts gespeichert.
- **PDFs, die eine Seite selbst erzeugt** (nur solange „Auch heruntergeladene PDFs senden“ an ist und nur auf den Seiten, die du erlaubt hast): Sie bleiben bis zu fünf Minuten im Speicher dieser Seite, weil sich so ein Download nicht erneut laden lässt. Gesendet werden nur die, die du herunterlädst.

**Was sie nicht tut**
- Sie sendet Daten nur an den Server, den du eingetragen hast, und an niemanden sonst. Keine Analyse, kein Tracking, keine Werbung.
- Sie liest keine Webseiten im Hintergrund mit. Nur wenn du „Ganze Seite als PDF senden“ wählst, läuft in diesem Tab einmalig ein Skript, das die Seite kopiert. Das einzige weitere Skript ist das oben beschriebene, das selbst erzeugte PDFs einer Seite aufhebt.
- Sie verkauft oder überträgt keine Daten und nutzt sie nur, um deine PDFs an deinen DocuElevate-Server zu senden.

**Eingeschränkte Nutzung (Limited Use)**
Die Nutzung von Informationen, die über Google-APIs empfangen werden, hält die [Nutzerdatenrichtlinie des Chrome Web Store](https://developer.chrome.com/docs/webstore/program-policies/user-data-faq) ein, einschließlich der Anforderungen zur eingeschränkten Nutzung. Daten dienen nur dazu, deine Unterlagen an deinen DocuElevate-Server zu senden, nie für Werbung oder Kreditentscheidungen. Der Entwickler bekommt durch die Erweiterung keinen Zugriff darauf.

**Übertragung und Speicherung**
Unterlagen und Token werden verschlüsselt übertragen (https). Unverschlüsseltes http geht nur bei einem Server in deinem eigenen Netz, zum Beispiel zu Hause. Der Token liegt im lokalen Speicher der Erweiterung in Chrome, den andere Webseiten und Erweiterungen nicht lesen können.

Was mit Dokumenten auf deinem DocuElevate-Server passiert, regelt dessen Betreiber und dessen Datenschutzerklärung. Den Server app.docuelevate.org betreibt der Entwickler dieser Erweiterung; seine Datenschutzerklärung steht unter https://www.docuelevate.org/privacy.

**Daten löschen**: Erweiterung entfernen oder ihre Daten unter `chrome://extensions` löschen.

**Kontakt**: support@docuelevate.org oder ein Issue unter https://github.com/christianlouis/DocuElevate/issues
