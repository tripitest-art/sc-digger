# Review-Takt: Modell, Backend und Familienprüfung

Der Review-Takt läuft nicht in diesem Repository, sondern als eigener Dienst auf dem
Homelab-Server, der die offenen Pull Requests dieser Repositories abarbeitet. Er liest den
Diff über die GitHub-API, schickt ihn an einen OpenAI-kompatiblen Endpunkt
(`POST <Basis-URL>/v1/chat/completions`) und schreibt das Ergebnis als Review-Kommentar
zurück. Dieses Dokument hält fest, welche Einstellungen er wertet und woran eine Änderung
scheitert — damit niemand beim Wechsel des Backends dieselben Fehler noch einmal macht.

## Einstellungen

| Name | Bedeutung |
|---|---|
| `LITELLM` | Basis-URL des Endpunkts, ohne `/v1`. Der Name stammt aus der Zeit, als dort ausschließlich ein LiteLLM-Gateway saß; gemeint ist ein beliebiger OpenAI-kompatibler Dienst. |
| `LITELLM_REVIEW_KEY` | Bearer-Token für diesen Endpunkt. Liegt ausschließlich in der geschützten Env-Datei des Dienstes, nie im Repository. |
| `REVIEW_MODEL` | Modell-ID für normale Diffs. |
| `REVIEW_MODEL_BIG` | Modell-ID ab 90.000 Zeichen Diff; dient gleichzeitig als Ausweichmodell, wenn `REVIEW_MODEL` nicht antwortet. |
| `REVIEWER_NAME` | Anzeigename in Review-Kommentar und Commit-Status. |

## Aktuelles Backend

Der Takt spricht einen gehosteten, OpenAI-kompatiblen Dienst an
(`https://api.synthetic.new`, ohne `/v1` im Wert), Reviewer-Modell ist
`hf:zai-org/GLM-5.3` (Familie `glm`, 512k Kontext). Ein LiteLLM-Gateway im eigenen Netz wird
dafür nicht mehr gebraucht; das Feld heißt nur aus historischen Gründen weiter `LITELLM`.
`REVIEW_MODEL_BIG` zeigt auf dasselbe Modell: Diffs über 400.000 Zeichen werden ohnehin
abgebrochen, ein zweites Modell mit größerem Kontext bringt dort nichts.

Router-Aliase ohne Familienbegriff im Namen sind für den Reviewer unbrauchbar, auch wenn der
Endpunkt sie bedient: `syn:large:text` etwa löst intern auf ein DeepSeek-Modell auf, fällt
durch die Familienprüfung und wäre zusätzlich nicht unabhängig vom Worker. Also die
HF-Modell-ID eintragen, nicht den Alias.

## Welche Quelle gewinnt

systemd liest die Einstellungen aus zwei Stellen: `EnvironmentFile=` (die geschützte
Env-Datei des Dienstes) und `Environment=` (in der Unit). **Die Env-Datei gewinnt** — das ist
in `systemd.exec(5)` festgelegt („Settings from these files override settings made with
Environment=") und nicht bloß eine Frage der Reihenfolge in der Unit. Wer nur die Unit
ansieht, hält deshalb veraltete Werte für wirksam.

Davon zu trennen ist die Einstellungsdatei des Takts (`AGENT_SETTINGS`, Vorgabe
`/etc/agent-settings.json`): Sie hat eine **feste Liste** zulässiger Namen, gewinnt vor der
Umgebung und kann `REVIEW_MODEL` und `REVIEWER_NAME` bewusst **nicht** setzen — ein falsches
Paar würde jeden Review sperren. `REVIEW_MODEL_BIG` steht dort nur mit einer festen
Alias-Auswahl; eine neue Modell-ID gehört deshalb in die Env-Datei, nicht in die
Einstellungsdatei (dort wird sie stillschweigend verworfen).

## Familienprüfung

Der Reviewer darf nie aus derselben Modellfamilie stammen wie der Worker, der den PR
geschrieben hat. Der Takt leitet die Familie aus dem **Namen** der Modell-ID ab und
verlangt:

1. `REVIEW_MODEL`, `REVIEW_MODEL_BIG` und `REVIEWER_NAME` sind je einer bekannten Familie
   zuzuordnen — sonst gilt die Konfiguration als unbrauchbar und es findet **gar kein**
   Review statt.
2. `REVIEWER_NAME` gehört zur selben Familie wie `REVIEW_MODEL`.
3. Für den Diff, der tatsächlich geprüft wird, unterscheidet sich die Familie des Workers
   von der des Reviewers.

Die Zuordnung erfolgt über Begriffe im Namen (`glm`, `gemini`, `deepseek`, `qwen`, `kimi`,
`claude`, `mistral`, `minimax`, `mimo`, `nemotron` …). Eine Modell-ID ohne solchen Begriff —
etwa ein reiner Platzhalter-Alias (`provider:large:text`) — ist damit **nicht** verwendbar,
auch wenn der Endpunkt sie einwandfrei bedient. Beim Wechsel des Backends also Modell-IDs
wählen, die den Familienbegriff tragen, und `REVIEWER_NAME` passend dazu setzen.

## Worker-Zeile im PR-Text

Der Takt prüft nur PRs, deren Text eine Zeile `Worker: <Familie> <Modell>` enthält; ohne
sie schreibt er eine Rückfrage statt eines Reviews. Für PRs ohne Worker-Issue (etwa reine
Doku) muss zusätzlich das Label `review-anfordern` gesetzt sein, sonst wird der PR nicht
ausgewählt.
