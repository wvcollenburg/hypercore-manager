"""
mail_texts.py — the texts of the mails HCM sends, in the dashboard's four languages (en, nl, de, fr).

Plain text only: it survives every mail client and relay, and nothing in it can be rendered differently
from what was meant. Each entry is (subject, body) with {placeholders}; mailer.render() fills them and
falls back to English for an unknown language. Add a kind in all four languages at once.
"""
from __future__ import annotations

LANGS = ('en', 'nl', 'de', 'fr')

TEXTS: dict[str, dict[str, tuple[str, str]]] = {
    'en': {
        'api_contact_confirm': ('HyperCore Manager: confirm the contact address of API client {name}',
                 'This address was entered as the contact of the API client "{name}" in HyperCore Manager. It receives the client\'s warnings: a token that is about to expire, that is not used, or that calls more than usual.\n\nOpen this link to confirm it:\n\n{link}\n\nThe link works for 7 days. If you did not expect this, ignore this mail.\n'),
        'api_unused': ('HyperCore Manager: API client {name} has not been used for {days} days',
                 'The token of the API client "{name}" has not been used for {days} days (last call: {last}).\n\nAfter {disable_days} days without a call the client is disabled, and only a new token brings it back. If the integration is no longer needed, revoke the client in HyperCore Manager under Settings → Access → API clients.\n\n{link}\n\nThis mail goes to the contact address of the API client{copy}.\n'),
        'api_disabled': ('HyperCore Manager: API client {name} was disabled after {days} days without use',
                 'The API client "{name}" made no call for {days} days and has been disabled. Its token no longer works.\n\nIf the integration is still needed, issue a new token in HyperCore Manager under Settings → Access → API clients and put it in the integration.\n\n{link}\n\nThis mail goes to the contact address of the API client{copy}.\n'),
        'api_expiring': ('HyperCore Manager: the token of API client {name} expires on {date}',
                 'The token of the API client "{name}" expires on {date}. After that the integration\'s calls are refused.\n\nIssue a new token in HyperCore Manager under Settings → Access → API clients and put it in the integration before then.\n\n{link}\n\nThis mail goes to the contact address of the API client{copy}.\n'),
        'api_expired': ('HyperCore Manager: the token of API client {name} has expired',
                 'The token of the API client "{name}" expired on {date}; its calls are refused.\n\nIf the integration is still needed, issue a new token in HyperCore Manager under Settings → Access → API clients.\n\n{link}\n\nThis mail goes to the contact address of the API client{copy}.\n'),
        'api_rate': ('HyperCore Manager: API client {name} calls more than usual',
                 'The API client "{name}" went over {level} calls a minute in {hours} different hours of the last 7 days (the limit is {limit} a minute; above it calls are refused).\n\nIf this is expected, an administrator can approve it in HyperCore Manager under Settings → Access → API clients. Otherwise check the integration\'s polling interval.\n\n{link}\n\nThis mail goes to the contact address of the API client{copy}.\n'),
        'vuln_new': ('HyperCore Manager: new critical vulnerabilities in {folder}',
                 'The latest vulnerability check found new findings that need attention in {folder}:\n\nVMs: {vms}\nKnown to be exploited: {kev}\nCritical: {critical}\nKnown to be exploited, not checkable by the scan (check by hand): {unchecked}\n\nThe details are in HyperCore Manager under Vulnerabilities (they are not sent by mail):\n\n{link}\n\nYou receive this as the closest administrator of this folder.\n'),
        'vuln_unmuted': ('HyperCore Manager: muted findings are open again in {folder}',
                 '{n} finding(s) you muted in {folder} are open again: HyperCore Manager lifted the mute because the risk went up (the vulnerability is now known to be exploited, or its severity rose).\n\nLook at them in HyperCore Manager under Vulnerabilities:\n\n{link}\n'),
        'vuln_mitigation': ('HyperCore Manager: a mitigation no longer holds in {folder}',
                 '{n} mitigation(s) in {folder} no longer hold in the latest read of the VM (a service enabled again, a firewall rule removed or disabled, a program installed again). Their mutes are lifted: the findings count and are mailed again.\n\nLook at them in HyperCore Manager under Vulnerabilities:\n\n{link}\n\nYou receive this because you set the mute, or as the closest administrator of this folder.\n'),
        'vuln_expiring': ('HyperCore Manager: mutes in {folder} end within a week',
                 '{n} mute(s) you set in {folder} end within a week. After that the findings count and are mailed again.\n\nFix them, or mute them again with a reason, in HyperCore Manager under Vulnerabilities:\n\n{link}\n'),
        'reset': ("Reset your HyperCore Manager password",
                  "Someone asked to reset the password of the HyperCore Manager account for this address.\n\n"
                  "Open this link to choose a new password:\n\n{link}\n\n"
                  "The link works once and for {minutes} minutes. If it was not you, ignore this mail: nothing changes.\n"),
        'email_confirm': ("Confirm your new address for HyperCore Manager",
                          "Your HyperCore Manager account is to sign in with this address from now on: {new}\n\n"
                          "Open this link to confirm it:\n\n{link}\n\n"
                          "The link works once and for {minutes} minutes. If you did not ask for this, ignore this mail.\n"),
        'email_notice': ("Your HyperCore Manager address was changed",
                         "Your HyperCore Manager account no longer signs in with this address; it now uses {new}.\n\n"
                         "If you did not do this, contact your administrator at once.\n"),
        'invite_new': ("You are invited to HyperCore Manager",
                       "You have been given access to {layer} in HyperCore Manager, as {role}.\n\n"
                       "Open this link to confirm your email address and choose a password:\n\n{link}\n\n"
                       "The link works once and for {hours} hours. If you did not expect this, ignore this mail.\n"),
        'invite_existing': ("New access in HyperCore Manager",
                            "You have been given access to {layer} in HyperCore Manager, as {role}.\n\n"
                            "Open this link and sign in with this email address to accept it:\n\n{link}\n\n"
                            "The link works once and for {hours} hours. If you did not expect this, ignore this mail.\n"),
        'activate': ("Your HyperCore Manager account needs a new password",
                     "Your HyperCore Manager account now signs in with this email address.\n\n"
                     "Open this link to confirm the address and choose a new password:\n\n{link}\n\n"
                     "The link works once and for {hours} hours. If you did not expect this, ignore this mail.\n"),
        'guest_request': ("HyperCore Manager: console access requested for {vm}",
                          "Someone asks for outside console access to a VM you may give it for.\n\n"
                          "VM: {vm} (cluster {cluster})\nGuest: {guest}\n\n"
                          "Approve or reject it in HyperCore Manager:\n\n{link}\n\n"
                          "Nothing is granted until someone approves it there. Anyone who may give this access can decide; "
                          "if a colleague already did, the link shows it.\n"),
        'verify_failed': ("HyperCore Manager: backup verification failed in {folder}",
                          "{n} restore point(s) in {folder} no longer match the checksums written when they were made. "
                          "A restore from these points, or from later points of the same chain, cannot be trusted.\n\n"
                          "{items}\n\n"
                          "Check the storage share, then make a new full backup "
                          "of these VMs (a new chain) as soon as you can.\n\n"
                          "HyperCore Manager: {link}\n\n"
                          "You receive this as the closest administrator of this folder.\n"),
        'verify_overdue': ("HyperCore Manager: backups in {folder} are not being verified",
                           "{n} backup chain(s) in {folder} have restore points that were not verified for twice the folder's interval.\n\n"
                           "{items}\n\n"
                           "Usually the proxies get too little time: widen the folder's verification hours, mark a passive cluster as "
                           "DR so its proxies verify around the clock, or check that the proxies are up.\n\n"
                           "HyperCore Manager: {link}\n\n"
                           "You receive this as the closest administrator of this folder.\n"),
        'test_failed': ('HyperCore Manager: test restore failed in {folder}',
                        '{n} test restore(s) in {folder} failed: the newest backup of these VMs was restored as a test VM and did not come up as it should.\n\n{items}\n\nThe backup may not be usable for a real restore. Look at the screenshot under Backup → Runs → Test restores, fix the cause and run the test again.\n\nHyperCore Manager: {link}\n\nYou receive this as the closest administrator of this folder.\n'),
        'test_overdue': ('HyperCore Manager: VMs in {folder} are not being test-restored',
                         "{n} VM(s) in a test plan of {folder} have had no passed test restore for twice the plan's interval.\n\n{items}\n\nCheck that the plan is enabled and that its target cluster has room and time for the tests.\n\nHyperCore Manager: {link}\n\nYou receive this as the closest administrator of this folder.\n"),
        'test': ("HyperCore Manager: test mail",
                 "This is a test mail from HyperCore Manager, sent by {actor}.\n\n"
                 "If you can read this, mail from HyperCore Manager reaches you.\n"),
    },
    'nl': {
        'api_contact_confirm': ('HyperCore Manager: bevestig het contactadres van API-client {name}',
                 'Dit adres is ingevuld als contact van de API-client "{name}" in HyperCore Manager. Het krijgt de waarschuwingen van de client: een token dat bijna verloopt, dat niet gebruikt wordt, of dat meer aanroept dan gewoonlijk.\n\nOpen deze link om het te bevestigen:\n\n{link}\n\nDe link werkt 7 dagen. Verwachtte je dit niet, negeer deze mail dan.\n'),
        'api_unused': ('HyperCore Manager: API-client {name} is {days} dagen niet gebruikt',
                 'Het token van de API-client "{name}" is {days} dagen niet gebruikt (laatste aanroep: {last}).\n\nNa {disable_days} dagen zonder aanroep wordt de client uitgeschakeld, en alleen een nieuw token brengt hem terug. Is de koppeling niet meer nodig, trek de client dan in in HyperCore Manager onder Instellingen → Toegang → API-clients.\n\n{link}\n\nDeze mail gaat naar het contactadres van de API-client{copy}.\n'),
        'api_disabled': ('HyperCore Manager: API-client {name} is uitgeschakeld na {days} dagen zonder gebruik',
                 'De API-client "{name}" heeft {days} dagen geen aanroep gedaan en is uitgeschakeld. Het token werkt niet meer.\n\nIs de koppeling nog nodig, geef dan een nieuw token uit in HyperCore Manager onder Instellingen → Toegang → API-clients en zet het in de koppeling.\n\n{link}\n\nDeze mail gaat naar het contactadres van de API-client{copy}.\n'),
        'api_expiring': ('HyperCore Manager: het token van API-client {name} verloopt op {date}',
                 'Het token van de API-client "{name}" verloopt op {date}. Daarna worden de aanroepen van de koppeling geweigerd.\n\nGeef voor die tijd een nieuw token uit in HyperCore Manager onder Instellingen → Toegang → API-clients en zet het in de koppeling.\n\n{link}\n\nDeze mail gaat naar het contactadres van de API-client{copy}.\n'),
        'api_expired': ('HyperCore Manager: het token van API-client {name} is verlopen',
                 'Het token van de API-client "{name}" is verlopen op {date}; de aanroepen worden geweigerd.\n\nIs de koppeling nog nodig, geef dan een nieuw token uit in HyperCore Manager onder Instellingen → Toegang → API-clients.\n\n{link}\n\nDeze mail gaat naar het contactadres van de API-client{copy}.\n'),
        'api_rate': ('HyperCore Manager: API-client {name} roept meer aan dan gewoonlijk',
                 'De API-client "{name}" ging in {hours} verschillende uren van de afgelopen 7 dagen boven {level} aanroepen per minuut (de grens is {limit} per minuut; daarboven worden aanroepen geweigerd).\n\nIs dit verwacht, dan kan een beheerder het goedkeuren in HyperCore Manager onder Instellingen → Toegang → API-clients. Kijk anders naar het poll-interval van de koppeling.\n\n{link}\n\nDeze mail gaat naar het contactadres van de API-client{copy}.\n'),
        'vuln_new': ('HyperCore Manager: nieuwe kritieke kwetsbaarheden in {folder}',
                 "De laatste kwetsbaarheidscontrole vond nieuwe bevindingen die aandacht nodig hebben in {folder}:\n\nVM's: {vms}\nBekend misbruikt: {kev}\nKritiek: {critical}\nBekend misbruikt, niet te controleren door de scan (controleer met de hand): {unchecked}\n\nDe details staan in HyperCore Manager onder Kwetsbaarheden (ze worden niet gemaild):\n\n{link}\n\nJe ontvangt dit als dichtstbijzijnde beheerder van deze map.\n"),
        'vuln_unmuted': ('HyperCore Manager: gedempte bevindingen weer open in {folder}',
                 '{n} bevinding(en) die je dempte in {folder} staan weer open: HyperCore Manager hief de demping op omdat het risico steeg (de kwetsbaarheid wordt nu aantoonbaar misbruikt, of de ernst ging omhoog).\n\nBekijk ze in HyperCore Manager onder Kwetsbaarheden:\n\n{link}\n'),
        'vuln_mitigation': ('HyperCore Manager: een mitigatie geldt niet meer in {folder}',
                 '{n} mitigatie(s) in {folder} gelden niet meer bij de laatste uitlezing van de VM (een service weer ingeschakeld, een firewallregel verwijderd of uitgeschakeld, een programma weer geïnstalleerd). De demping is opgeheven: de bevindingen tellen weer mee en worden weer gemaild.\n\nBekijk ze in HyperCore Manager onder Kwetsbaarheden:\n\n{link}\n\nJe ontvangt dit omdat je de demping instelde, of als dichtstbijzijnde beheerder van deze map.\n'),
        'vuln_expiring': ('HyperCore Manager: dempingen in {folder} lopen binnen een week af',
                 '{n} demping(en) die je instelde in {folder} lopen binnen een week af. Daarna tellen de bevindingen weer mee en worden ze weer gemaild.\n\nLos ze op, of demp ze opnieuw met een reden, in HyperCore Manager onder Kwetsbaarheden:\n\n{link}\n'),
        'reset': ("Je HyperCore Manager-wachtwoord herstellen",
                  "Iemand vroeg om het wachtwoord te herstellen van het HyperCore Manager-account met dit adres.\n\n"
                  "Open deze link om een nieuw wachtwoord te kiezen:\n\n{link}\n\n"
                  "De link werkt één keer en {minutes} minuten lang. Was jij het niet, negeer deze mail dan: er verandert niets.\n"),
        'email_confirm': ("Bevestig je nieuwe adres voor HyperCore Manager",
                          "Je HyperCore Manager-account logt voortaan in met dit adres: {new}\n\n"
                          "Open deze link om het te bevestigen:\n\n{link}\n\n"
                          "De link werkt één keer en {minutes} minuten lang. Heb je hier niet om gevraagd, negeer deze mail dan.\n"),
        'email_notice': ("Je HyperCore Manager-adres is gewijzigd",
                         "Je HyperCore Manager-account logt niet meer in met dit adres; het gebruikt nu {new}.\n\n"
                         "Heb je dit niet zelf gedaan, neem dan meteen contact op met je beheerder.\n"),
        'invite_new': ("Je bent uitgenodigd voor HyperCore Manager",
                       "Je hebt toegang gekregen tot {layer} in HyperCore Manager, als {role}.\n\n"
                       "Open deze link om je e-mailadres te bevestigen en een wachtwoord te kiezen:\n\n{link}\n\n"
                       "De link werkt één keer en {hours} uur lang. Verwachtte je dit niet, negeer deze mail dan.\n"),
        'invite_existing': ("Nieuwe toegang in HyperCore Manager",
                            "Je hebt toegang gekregen tot {layer} in HyperCore Manager, als {role}.\n\n"
                            "Open deze link en log in met dit e-mailadres om de toegang te aanvaarden:\n\n{link}\n\n"
                            "De link werkt één keer en {hours} uur lang. Verwachtte je dit niet, negeer deze mail dan.\n"),
        'activate': ("Je HyperCore Manager-account heeft een nieuw wachtwoord nodig",
                     "Je HyperCore Manager-account logt voortaan in met dit e-mailadres.\n\n"
                     "Open deze link om het adres te bevestigen en een nieuw wachtwoord te kiezen:\n\n{link}\n\n"
                     "De link werkt één keer en {hours} uur lang. Verwachtte je dit niet, negeer deze mail dan.\n"),
        'guest_request': ("HyperCore Manager: consoletoegang aangevraagd voor {vm}",
                          "Iemand vraagt externe consoletoegang tot een VM waarvoor jij die toegang mag geven.\n\n"
                          "VM: {vm} (cluster {cluster})\nGast: {guest}\n\n"
                          "Keur de aanvraag goed of af in HyperCore Manager:\n\n{link}\n\n"
                          "Er wordt niets gegeven tot iemand de aanvraag daar goedkeurt. Iedereen die deze toegang mag geven kan beslissen; "
                          "heeft een collega dat al gedaan, dan toont de link het.\n"),
        'verify_failed': ("HyperCore Manager: controle van back-ups mislukt in {folder}",
                          "{n} herstelpunt(en) in {folder} komen niet meer overeen met de controlesommen van toen ze gemaakt werden. "
                          "Een herstel van deze punten, of van latere punten van dezelfde keten, is niet betrouwbaar.\n\n"
                          "{items}\n\n"
                          "Controleer de opslagshare en maak zo snel mogelijk "
                          "een nieuwe volledige back-up van deze VM's (een nieuwe keten).\n\n"
                          "HyperCore Manager: {link}\n\n"
                          "Je ontvangt dit als dichtstbijzijnde beheerder van deze map.\n"),
        'verify_overdue': ("HyperCore Manager: back-ups in {folder} worden niet gecontroleerd",
                           "{n} back-upketen(s) in {folder} hebben herstelpunten die twee keer de interval van de map niet gecontroleerd zijn.\n\n"
                           "{items}\n\n"
                           "Meestal krijgen de proxy's te weinig tijd: verruim de controle-uren van de map, markeer een passief cluster "
                           "als DR zodat de proxy's daar de klok rond controleren, of kijk of de proxy's draaien.\n\n"
                           "HyperCore Manager: {link}\n\n"
                           "Je ontvangt dit als dichtstbijzijnde beheerder van deze map.\n"),
        'test_failed': ('HyperCore Manager: testherstel mislukt in {folder}',
                        "{n} testherstel(len) in {folder} mislukt: de nieuwste back-up van deze VM's is als test-VM hersteld en kwam niet op zoals het hoort.\n\n{items}\n\nDe back-up is mogelijk niet bruikbaar voor een echt herstel. Bekijk de schermafbeelding onder Back-up → Runs → Testherstel, los de oorzaak op en test opnieuw.\n\nHyperCore Manager: {link}\n\nJe ontvangt dit als dichtstbijzijnde beheerder van deze map.\n"),
        'test_overdue': ("HyperCore Manager: VM's in {folder} worden niet testhersteld",
                         "{n} VM('s) in een testplan van {folder} hebben twee keer de interval van het plan geen geslaagd testherstel gehad.\n\n{items}\n\nControleer of het plan aan staat en of het doelcluster ruimte en tijd heeft voor de tests.\n\nHyperCore Manager: {link}\n\nJe ontvangt dit als dichtstbijzijnde beheerder van deze map.\n"),
        'test': ("HyperCore Manager: testmail",
                 "Dit is een testmail van HyperCore Manager, verstuurd door {actor}.\n\n"
                 "Als je dit kunt lezen, komt mail van HyperCore Manager bij je aan.\n"),
    },
    'de': {
        'api_contact_confirm': ('HyperCore Manager: Kontaktadresse des API-Clients {name} bestätigen',
                 'Diese Adresse wurde als Kontakt des API-Clients "{name}" in HyperCore Manager eingetragen. Sie erhält die Warnungen des Clients: ein Token, das bald abläuft, nicht genutzt wird oder mehr Aufrufe macht als üblich.\n\nÖffnen Sie diesen Link, um sie zu bestätigen:\n\n{link}\n\nDer Link gilt 7 Tage. Wenn Sie das nicht erwartet haben, ignorieren Sie diese Mail.\n'),
        'api_unused': ('HyperCore Manager: API-Client {name} wurde {days} Tage nicht genutzt',
                 'Das Token des API-Clients "{name}" wurde {days} Tage nicht genutzt (letzter Aufruf: {last}).\n\nNach {disable_days} Tagen ohne Aufruf wird der Client deaktiviert, und nur ein neues Token bringt ihn zurück. Wird die Integration nicht mehr gebraucht, widerrufen Sie den Client in HyperCore Manager unter Einstellungen → Zugriff → API-Clients.\n\n{link}\n\nDiese Mail geht an die Kontaktadresse des API-Clients{copy}.\n'),
        'api_disabled': ('HyperCore Manager: API-Client {name} nach {days} Tagen ohne Nutzung deaktiviert',
                 'Der API-Client "{name}" hat {days} Tage keinen Aufruf gemacht und wurde deaktiviert. Sein Token funktioniert nicht mehr.\n\nWird die Integration noch gebraucht, stellen Sie in HyperCore Manager unter Einstellungen → Zugriff → API-Clients ein neues Token aus und tragen Sie es in der Integration ein.\n\n{link}\n\nDiese Mail geht an die Kontaktadresse des API-Clients{copy}.\n'),
        'api_expiring': ('HyperCore Manager: Das Token des API-Clients {name} läuft am {date} ab',
                 'Das Token des API-Clients "{name}" läuft am {date} ab. Danach werden die Aufrufe der Integration abgewiesen.\n\nStellen Sie vorher in HyperCore Manager unter Einstellungen → Zugriff → API-Clients ein neues Token aus und tragen Sie es in der Integration ein.\n\n{link}\n\nDiese Mail geht an die Kontaktadresse des API-Clients{copy}.\n'),
        'api_expired': ('HyperCore Manager: Das Token des API-Clients {name} ist abgelaufen',
                 'Das Token des API-Clients "{name}" ist am {date} abgelaufen; seine Aufrufe werden abgewiesen.\n\nWird die Integration noch gebraucht, stellen Sie in HyperCore Manager unter Einstellungen → Zugriff → API-Clients ein neues Token aus.\n\n{link}\n\nDiese Mail geht an die Kontaktadresse des API-Clients{copy}.\n'),
        'api_rate': ('HyperCore Manager: API-Client {name} macht mehr Aufrufe als üblich',
                 'Der API-Client "{name}" lag in {hours} verschiedenen Stunden der letzten 7 Tage über {level} Aufrufen pro Minute (die Grenze ist {limit} pro Minute; darüber werden Aufrufe abgewiesen).\n\nIst das so gewollt, kann ein Administrator es in HyperCore Manager unter Einstellungen → Zugriff → API-Clients genehmigen. Prüfen Sie sonst das Abfrageintervall der Integration.\n\n{link}\n\nDiese Mail geht an die Kontaktadresse des API-Clients{copy}.\n'),
        'vuln_new': ('HyperCore Manager: neue kritische Schwachstellen in {folder}',
                 'Die letzte Schwachstellenprüfung hat in {folder} neue Befunde gefunden, die Aufmerksamkeit brauchen:\n\nVMs: {vms}\nBekannt ausgenutzt: {kev}\nKritisch: {critical}\nBekannt ausgenutzt, vom Scan nicht prüfbar (von Hand prüfen): {unchecked}\n\nDie Details stehen in HyperCore Manager unter Schwachstellen (sie werden nicht gemailt):\n\n{link}\n\nSie erhalten dies als nächstgelegener Administrator dieses Ordners.\n'),
        'vuln_unmuted': ('HyperCore Manager: stummgeschaltete Befunde in {folder} wieder offen',
                 '{n} Befund(e), die Sie in {folder} stummgeschaltet haben, sind wieder offen: HyperCore Manager hat die Stummschaltung aufgehoben, weil das Risiko gestiegen ist (die Schwachstelle wird nun nachweislich ausgenutzt, oder ihr Schweregrad stieg).\n\nSehen Sie sie sich in HyperCore Manager unter Schwachstellen an:\n\n{link}\n'),
        'vuln_mitigation': ('HyperCore Manager: eine Abschwächung greift in {folder} nicht mehr',
                 '{n} Abschwächung(en) in {folder} greifen bei der letzten Auslesung der VM nicht mehr (ein Dienst wieder aktiviert, eine Firewall-Regel entfernt oder deaktiviert, ein Programm wieder installiert). Die Stummschaltung ist aufgehoben: Die Befunde zählen wieder und werden wieder gemailt.\n\nSehen Sie sie in HyperCore Manager unter Schwachstellen an:\n\n{link}\n\nSie erhalten dies, weil Sie die Stummschaltung gesetzt haben, oder als nächster Administrator dieses Ordners.\n'),
        'vuln_expiring': ('HyperCore Manager: Stummschaltungen in {folder} enden innerhalb einer Woche',
                 '{n} Stummschaltung(en), die Sie in {folder} gesetzt haben, enden innerhalb einer Woche. Danach zählen die Befunde wieder und werden wieder gemailt.\n\nBeheben Sie sie oder schalten Sie sie mit Begründung erneut stumm, in HyperCore Manager unter Schwachstellen:\n\n{link}\n'),
        'reset': ("Ihr HyperCore-Manager-Passwort zurücksetzen",
                  "Jemand hat das Zurücksetzen des Passworts für das HyperCore-Manager-Konto mit dieser Adresse angefordert.\n\n"
                  "Öffnen Sie diesen Link, um ein neues Passwort zu wählen:\n\n{link}\n\n"
                  "Der Link funktioniert einmal und {minutes} Minuten lang. Waren Sie es nicht, ignorieren Sie diese Mail: es ändert sich nichts.\n"),
        'email_confirm': ("Bestätigen Sie Ihre neue Adresse für HyperCore Manager",
                          "Ihr HyperCore-Manager-Konto meldet sich künftig mit dieser Adresse an: {new}\n\n"
                          "Öffnen Sie diesen Link, um sie zu bestätigen:\n\n{link}\n\n"
                          "Der Link funktioniert einmal und {minutes} Minuten lang. Haben Sie das nicht angefordert, ignorieren Sie diese Mail.\n"),
        'email_notice': ("Ihre HyperCore-Manager-Adresse wurde geändert",
                         "Ihr HyperCore-Manager-Konto meldet sich nicht mehr mit dieser Adresse an; es verwendet jetzt {new}.\n\n"
                         "Wenn Sie das nicht waren, wenden Sie sich sofort an Ihren Administrator.\n"),
        'invite_new': ("Sie sind zu HyperCore Manager eingeladen",
                       "Sie haben Zugriff auf {layer} in HyperCore Manager erhalten, als {role}.\n\n"
                       "Öffnen Sie diesen Link, um Ihre E-Mail-Adresse zu bestätigen und ein Passwort zu wählen:\n\n{link}\n\n"
                       "Der Link funktioniert einmal und {hours} Stunden lang. Wenn Sie das nicht erwartet haben, ignorieren Sie diese Mail.\n"),
        'invite_existing': ("Neuer Zugriff in HyperCore Manager",
                            "Sie haben Zugriff auf {layer} in HyperCore Manager erhalten, als {role}.\n\n"
                            "Öffnen Sie diesen Link und melden Sie sich mit dieser E-Mail-Adresse an, um ihn anzunehmen:\n\n{link}\n\n"
                            "Der Link funktioniert einmal und {hours} Stunden lang. Wenn Sie das nicht erwartet haben, ignorieren Sie diese Mail.\n"),
        'activate': ("Ihr HyperCore-Manager-Konto braucht ein neues Passwort",
                     "Ihr HyperCore-Manager-Konto meldet sich jetzt mit dieser E-Mail-Adresse an.\n\n"
                     "Öffnen Sie diesen Link, um die Adresse zu bestätigen und ein neues Passwort zu wählen:\n\n{link}\n\n"
                     "Der Link funktioniert einmal und {hours} Stunden lang. Wenn Sie das nicht erwartet haben, ignorieren Sie diese Mail.\n"),
        'guest_request': ("HyperCore Manager: Konsolenzugang für {vm} beantragt",
                          "Jemand beantragt externen Konsolenzugang zu einer VM, für die Sie diesen Zugang vergeben dürfen.\n\n"
                          "VM: {vm} (Cluster {cluster})\nGast: {guest}\n\n"
                          "Genehmigen oder ablehnen in HyperCore Manager:\n\n{link}\n\n"
                          "Es wird nichts vergeben, bis jemand den Antrag dort genehmigt. Jeder, der diesen Zugang vergeben darf, kann entscheiden; "
                          "hat ein Kollege das schon getan, zeigt der Link es an.\n"),
        'verify_failed': ("HyperCore Manager: Prüfung von Backups in {folder} fehlgeschlagen",
                          "{n} Wiederherstellungspunkt(e) in {folder} stimmen nicht mehr mit den beim Erstellen geschriebenen Prüfsummen überein. "
                          "Einer Wiederherstellung aus diesen Punkten oder aus späteren Punkten derselben Kette ist nicht zu trauen.\n\n"
                          "{items}\n\n"
                          "Prüfen Sie die Speicherfreigabe und erstellen Sie so bald "
                          "wie möglich ein neues Vollbackup dieser VMs (eine neue Kette).\n\n"
                          "HyperCore Manager: {link}\n\n"
                          "Sie erhalten dies als nächstgelegener Administrator dieses Ordners.\n"),
        'verify_overdue': ("HyperCore Manager: Backups in {folder} werden nicht geprüft",
                           "{n} Backup-Kette(n) in {folder} haben Wiederherstellungspunkte, die seit dem doppelten Intervall des Ordners nicht geprüft wurden.\n\n"
                           "{items}\n\n"
                           "Meist bekommen die Proxys zu wenig Zeit: erweitern Sie die Prüfzeiten des Ordners, markieren Sie einen passiven "
                           "Cluster als DR, damit seine Proxys rund um die Uhr prüfen, oder prüfen Sie, ob die Proxys laufen.\n\n"
                           "HyperCore Manager: {link}\n\n"
                           "Sie erhalten dies als nächstgelegener Administrator dieses Ordners.\n"),
        'test_failed': ('HyperCore Manager: Test-Wiederherstellung in {folder} fehlgeschlagen',
                        '{n} Test-Wiederherstellung(en) in {folder} fehlgeschlagen: das neueste Backup dieser VMs wurde als Test-VM wiederhergestellt und startete nicht wie erwartet.\n\n{items}\n\nDas Backup ist für eine echte Wiederherstellung möglicherweise nicht brauchbar. Sehen Sie sich den Screenshot unter Backup → Läufe → Test-Wiederherstellungen an, beheben Sie die Ursache und testen Sie erneut.\n\nHyperCore Manager: {link}\n\nSie erhalten dies als nächstgelegener Administrator dieses Ordners.\n'),
        'test_overdue': ('HyperCore Manager: VMs in {folder} werden nicht testweise wiederhergestellt',
                         '{n} VM(s) in einem Testplan von {folder} hatten seit dem doppelten Intervall des Plans keine erfolgreiche Test-Wiederherstellung.\n\n{items}\n\nPrüfen Sie, ob der Plan aktiv ist und ob sein Zielcluster Platz und Zeit für die Tests hat.\n\nHyperCore Manager: {link}\n\nSie erhalten dies als nächstgelegener Administrator dieses Ordners.\n'),
        'test': ("HyperCore Manager: Testmail",
                 "Dies ist eine Testmail von HyperCore Manager, gesendet von {actor}.\n\n"
                 "Wenn Sie dies lesen können, erreicht Sie Mail von HyperCore Manager.\n"),
    },
    'fr': {
        'api_contact_confirm': ("HyperCore Manager : confirmez l'adresse de contact du client API {name}",
                 'Cette adresse a été saisie comme contact du client API "{name}" dans HyperCore Manager. Elle reçoit les avertissements du client : un jeton qui va expirer, qui n\'est pas utilisé, ou qui fait plus d\'appels que d\'habitude.\n\nOuvrez ce lien pour la confirmer :\n\n{link}\n\nLe lien est valable 7 jours. Si vous ne vous y attendiez pas, ignorez ce message.\n'),
        'api_unused': ("HyperCore Manager : le client API {name} n'a pas été utilisé depuis {days} jours",
                 'Le jeton du client API "{name}" n\'a pas été utilisé depuis {days} jours (dernier appel : {last}).\n\nAprès {disable_days} jours sans appel, le client est désactivé, et seul un nouveau jeton le rétablit. Si l\'intégration n\'est plus utile, révoquez le client dans HyperCore Manager sous Paramètres → Accès → Clients API.\n\n{link}\n\nCe message est envoyé à l\'adresse de contact du client API{copy}.\n'),
        'api_disabled': ('HyperCore Manager : le client API {name} a été désactivé après {days} jours sans utilisation',
                 'Le client API "{name}" n\'a fait aucun appel pendant {days} jours et a été désactivé. Son jeton ne fonctionne plus.\n\nSi l\'intégration est encore utile, émettez un nouveau jeton dans HyperCore Manager sous Paramètres → Accès → Clients API et mettez-le dans l\'intégration.\n\n{link}\n\nCe message est envoyé à l\'adresse de contact du client API{copy}.\n'),
        'api_expiring': ('HyperCore Manager : le jeton du client API {name} expire le {date}',
                 'Le jeton du client API "{name}" expire le {date}. Ensuite, les appels de l\'intégration sont refusés.\n\nÉmettez un nouveau jeton avant cette date dans HyperCore Manager sous Paramètres → Accès → Clients API et mettez-le dans l\'intégration.\n\n{link}\n\nCe message est envoyé à l\'adresse de contact du client API{copy}.\n'),
        'api_expired': ('HyperCore Manager : le jeton du client API {name} a expiré',
                 'Le jeton du client API "{name}" a expiré le {date} ; ses appels sont refusés.\n\nSi l\'intégration est encore utile, émettez un nouveau jeton dans HyperCore Manager sous Paramètres → Accès → Clients API.\n\n{link}\n\nCe message est envoyé à l\'adresse de contact du client API{copy}.\n'),
        'api_rate': ("HyperCore Manager : le client API {name} fait plus d'appels que d'habitude",
                 'Le client API "{name}" a dépassé {level} appels par minute pendant {hours} heures différentes des 7 derniers jours (la limite est de {limit} par minute ; au-delà, les appels sont refusés).\n\nSi c\'est prévu, un administrateur peut l\'approuver dans HyperCore Manager sous Paramètres → Accès → Clients API. Sinon, vérifiez l\'intervalle d\'interrogation de l\'intégration.\n\n{link}\n\nCe message est envoyé à l\'adresse de contact du client API{copy}.\n'),
        'vuln_new': ('HyperCore Manager : nouvelles vulnérabilités critiques dans {folder}',
                 "La dernière vérification des vulnérabilités a trouvé de nouveaux constats à traiter dans {folder} :\n\nVM : {vms}\nExploitées connues : {kev}\nCritiques : {critical}\nExploitées connues, non vérifiables par l'analyse (à vérifier à la main) : {unchecked}\n\nLes détails sont dans HyperCore Manager, sous Vulnérabilités (ils ne sont pas envoyés par e-mail) :\n\n{link}\n\nVous recevez ce message en tant qu'administrateur le plus proche de ce dossier.\n"),
        'vuln_unmuted': ('HyperCore Manager : des constats en sourdine sont rouverts dans {folder}',
                 '{n} constat(s) que vous aviez mis en sourdine dans {folder} sont rouverts : HyperCore Manager a levé la sourdine car le risque a augmenté (la vulnérabilité est désormais exploitée, ou sa gravité a augmenté).\n\nConsultez-les dans HyperCore Manager, sous Vulnérabilités :\n\n{link}\n'),
        'vuln_mitigation': ("HyperCore Manager : une atténuation ne tient plus dans {folder}",
                 "{n} atténuation(s) dans {folder} ne tiennent plus lors de la dernière lecture de la VM (un service réactivé, une règle de pare-feu supprimée ou désactivée, un programme réinstallé). Leur mise en sourdine est levée : les constats comptent et sont de nouveau envoyés par mail.\n\nConsultez-les dans HyperCore Manager sous Vulnérabilités :\n\n{link}\n\nVous recevez ceci parce que vous avez mis la sourdine, ou en tant qu'administrateur le plus proche de ce dossier.\n"),
        'vuln_expiring': ("HyperCore Manager : des mises en sourdine dans {folder} prennent fin d'ici une semaine",
                 "{n} mise(s) en sourdine que vous avez définie(s) dans {folder} prennent fin d'ici une semaine. Ensuite, les constats sont de nouveau comptés et envoyés.\n\nCorrigez-les, ou remettez-les en sourdine avec une raison, dans HyperCore Manager, sous Vulnérabilités :\n\n{link}\n"),
        'reset': ("Réinitialiser votre mot de passe HyperCore Manager",
                  "Quelqu'un a demandé la réinitialisation du mot de passe du compte HyperCore Manager de cette adresse.\n\n"
                  "Ouvrez ce lien pour choisir un nouveau mot de passe :\n\n{link}\n\n"
                  "Le lien fonctionne une fois, pendant {minutes} minutes. Si ce n'était pas vous, ignorez cet e-mail : rien ne change.\n"),
        'email_confirm': ("Confirmez votre nouvelle adresse pour HyperCore Manager",
                          "Votre compte HyperCore Manager se connectera désormais avec cette adresse : {new}\n\n"
                          "Ouvrez ce lien pour la confirmer :\n\n{link}\n\n"
                          "Le lien fonctionne une fois, pendant {minutes} minutes. Si vous ne l'avez pas demandé, ignorez cet e-mail.\n"),
        'email_notice': ("Votre adresse HyperCore Manager a été modifiée",
                         "Votre compte HyperCore Manager ne se connecte plus avec cette adresse ; il utilise maintenant {new}.\n\n"
                         "Si ce n'était pas vous, contactez immédiatement votre administrateur.\n"),
        'invite_new': ("Vous êtes invité à HyperCore Manager",
                       "Vous avez reçu un accès à {layer} dans HyperCore Manager, en tant que {role}.\n\n"
                       "Ouvrez ce lien pour confirmer votre adresse e-mail et choisir un mot de passe :\n\n{link}\n\n"
                       "Le lien fonctionne une fois, pendant {hours} heures. Si vous ne vous y attendiez pas, ignorez cet e-mail.\n"),
        'invite_existing': ("Nouvel accès dans HyperCore Manager",
                            "Vous avez reçu un accès à {layer} dans HyperCore Manager, en tant que {role}.\n\n"
                            "Ouvrez ce lien et connectez-vous avec cette adresse e-mail pour l'accepter :\n\n{link}\n\n"
                            "Le lien fonctionne une fois, pendant {hours} heures. Si vous ne vous y attendiez pas, ignorez cet e-mail.\n"),
        'activate': ("Votre compte HyperCore Manager a besoin d'un nouveau mot de passe",
                     "Votre compte HyperCore Manager se connecte désormais avec cette adresse e-mail.\n\n"
                     "Ouvrez ce lien pour confirmer l'adresse et choisir un nouveau mot de passe :\n\n{link}\n\n"
                     "Le lien fonctionne une fois, pendant {hours} heures. Si vous ne vous y attendiez pas, ignorez cet e-mail.\n"),
        'guest_request': ("HyperCore Manager : accès console demandé pour {vm}",
                          "Quelqu'un demande un accès console externe à une VM pour laquelle vous pouvez donner cet accès.\n\n"
                          "VM : {vm} (cluster {cluster})\nInvité : {guest}\n\n"
                          "Approuvez ou refusez la demande dans HyperCore Manager :\n\n{link}\n\n"
                          "Rien n'est accordé tant que personne ne l'a approuvée là-bas. Toute personne autorisée à donner cet accès peut décider ; "
                          "si un collègue l'a déjà fait, le lien l'indique.\n"),
        'verify_failed': ("HyperCore Manager : échec de la vérification des sauvegardes dans {folder}",
                          "{n} point(s) de restauration dans {folder} ne correspondent plus aux sommes de contrôle écrites lors de leur création. "
                          "Une restauration depuis ces points, ou depuis des points ultérieurs de la même chaîne, n'est pas fiable.\n\n"
                          "{items}\n\n"
                          "Contrôlez le partage de stockage, puis faites dès que "
                          "possible une nouvelle sauvegarde complète de ces VM (une nouvelle chaîne).\n\n"
                          "HyperCore Manager : {link}\n\n"
                          "Vous recevez ce message en tant qu'administrateur le plus proche de ce dossier.\n"),
        'verify_overdue': ("HyperCore Manager : les sauvegardes de {folder} ne sont pas vérifiées",
                           "{n} chaîne(s) de sauvegarde dans {folder} ont des points de restauration non vérifiés depuis deux fois l'intervalle du dossier.\n\n"
                           "{items}\n\n"
                           "En général les proxys ont trop peu de temps : élargissez les heures de vérification du dossier, marquez un cluster "
                           "passif comme PRA pour que ses proxys vérifient en continu, ou vérifiez que les proxys tournent.\n\n"
                           "HyperCore Manager : {link}\n\n"
                           "Vous recevez ce message en tant qu'administrateur le plus proche de ce dossier.\n"),
        'test_failed': ('HyperCore Manager : échec de restauration de test dans {folder}',
                        "{n} restauration(s) de test dans {folder} ont échoué : la sauvegarde la plus récente de ces VM a été restaurée comme VM de test et n'a pas démarré comme prévu.\n\n{items}\n\nLa sauvegarde n'est peut-être pas utilisable pour une vraie restauration. Consultez la capture d'écran dans Sauvegarde → Exécutions → Restaurations de test, corrigez la cause et relancez le test.\n\nHyperCore Manager : {link}\n\nVous recevez ce message en tant qu'administrateur le plus proche de ce dossier.\n"),
        'test_overdue': ('HyperCore Manager : les VM de {folder} ne sont pas testées par restauration',
                         "{n} VM d'un plan de test de {folder} n'ont eu aucune restauration de test réussie depuis deux fois l'intervalle du plan.\n\n{items}\n\nVérifiez que le plan est actif et que son cluster cible a la place et le temps pour les tests.\n\nHyperCore Manager : {link}\n\nVous recevez ce message en tant qu'administrateur le plus proche de ce dossier.\n"),
        'test': ("HyperCore Manager : e-mail de test",
                 "Ceci est un e-mail de test de HyperCore Manager, envoyé par {actor}.\n\n"
                 "Si vous pouvez lire ceci, les e-mails de HyperCore Manager vous parviennent.\n"),
    },
}
