# ✦ Vasco AI — Agent IA autonome

**Vasco** est un agent IA qui ne se contente pas de répondre : il **planifie, utilise des outils, lit les résultats et recommence** jusqu'à pouvoir donner une réponse vérifiée et sourcée. Chaque étape (réflexion, appel d'outil, résultat) s'affiche **en direct** dans l'interface.

Il comprend et répond en **Français, Darija marocaine, Arabe et Anglais**.

## 🧠 Comment fonctionne l'agent

```
Question ─► Modèle ─► appels d'outils (en parallèle) ─► résultats ─► Modèle ─► … ─► Réponse finale
```

- **Boucle agentique** avec appel d'outils natif (function calling) chez tous les fournisseurs, jusqu'à 8 étapes, puis réponse forcée.
- **Streaming temps réel** (Server-Sent Events) : réflexion, outils, tokens de la réponse.
- **Bouton Stop**, **Régénérer**, statistiques par réponse (étapes, outils, durée).
- Sources numérotées et cliquables sous chaque réponse.

### Outils

| Outil | Rôle |
|---|---|
| 🔎 `web_search` | Recherche Web et actualités (DuckDuckGo, Google News, Wikipedia) |
| 📖 `fetch_url` | Lit une page Web ou un PDF en entier (protection SSRF : hôtes privés refusés) |
| 🧮 `calculator` | Calcul exact sécurisé (évaluation AST, jamais `eval`) |
| 🕒 `get_datetime` | Date et heure, par fuseau horaire |
| 🎨 `generate_image` | Génération d'images |
| 🐍 `run_python` | Exécution de code Python *(désactivé par défaut, voir `.env.example`)* |

## 🔌 Modèles

| Fournisseur | Modèles | Clé |
|---|---|---|
| ⚡ Vasco Cloud | GPT-OSS via Pollinations | Aucune (clé gratuite recommandée) |
| 🟠 Anthropic | Claude Opus 5.5, Sonnet 5.5, Haiku 5.5 | `ANTHROPIC_API_KEY` |
| 🟢 OpenAI | GPT-5, GPT-5 mini, GPT-4.1 | `OPENAI_API_KEY` |
| ✨ Google | Gemini 2.5 Pro / Flash / Flash-Lite | `GEMINI_API_KEY` |
| 🐋 DeepSeek | Chat, Reasoner | `DEEPSEEK_API_KEY` |
| 🌐 OpenRouter | Tout le catalogue | `OPENROUTER_API_KEY` |
| 🦙 Ollama | Modèles locaux (Qwen 3, Llama…) | — |

N'importe quel autre ID de modèle peut être saisi dans le sélecteur (« Autre modèle »).

> **Mode gratuit sans clé :** le moteur gratuit limite à **1 réponse toutes les 45 s par IP**. L'agent fait alors un seul tour d'outils puis répond (≈ 45-60 s quand un outil est utilisé). Une clé gratuite sur [enter.pollinations.ai](https://enter.pollinations.ai), ou une clé Gemini, supprime cette attente. Le petit modèle gratuit peut aussi faire des erreurs de calcul ; les modèles Claude, GPT ou Gemini suivent bien mieux les consignes.

## 🚀 Lancer Vasco

**Windows :** double-cliquez sur `start_vasco.bat`.

**Ligne de commande :**
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py
```
Puis ouvrez **http://localhost:8000**.

**Développement de l'interface :**
```powershell
cd react-app; npm install; npm run dev     # http://localhost:5173
npm run build                              # régénère /frontend servi par FastAPI
```

## 🗂️ Structure

```
backend/
  agent/
    tools.py     registre des outils (schémas JSON, validation, sécurité)
    llm.py       adaptateurs streaming par fournisseur (OpenAI-compatible, Claude SDK, Gemini)
    runner.py    boucle de l'agent + événements SSE
  main.py        API FastAPI (/api/agent/stream, auth, upload, TTS…)
react-app/src/
  components/AgentMessage.jsx   timeline : réflexion, cartes d'outils, réponse, sources
  lib/api.js                    client SSE authentifié
  lib/markdown.js               rendu Markdown assaini (DOMPurify)
```

## ⚙️ Fiabilité de l'agent

- **Temps limite global** (`AGENT_TIMEOUT_S`, 240 s ; 60 s en vocal) : passé ce délai la réponse s'arrête avec ce
  qui a été écrit ; quand il reste moins de 25 s, l'agent répond au lieu de lancer de nouveaux outils.
- **Annulation** : le bouton Stop appelle `POST /api/agent/runs/{id}/cancel` ; le serveur (quelle que soit
  l'instance) arrête le modèle et les outils en moins de ~2 s. Une page fermée annule aussi la réponse.
- **Outils** : 16 appels par réponse, 8 par étape, exécutés en parallèle (4 à la fois, 2 pour les outils lourds),
  appels identiques fusionnés, délai propre à chaque outil ; quotas quotidiens par utilisateur
  (`AGENT_TOOL_CALLS_PER_DAY`, `AGENT_MEDIA_PER_DAY`).
- **Erreurs des fournisseurs** ramenées à un même vocabulaire (`auth`, `quota`, `rate_limit`, `overloaded`,
  `server`, `timeout`, `network`, `context_length`, `content_filter`, `not_found`, `bad_request`) et un même
  message en français ; les erreurs passagères sont relancées (2 fois, attente exponentielle ou `Retry-After`)
  tant qu'aucun texte n'a été envoyé.
- **Suivi** : chaque réponse est enregistrée (`agent_runs` : statut, durée, outils, tokens, coût estimé, code
  d'erreur). L'utilisateur voit sa consommation sur 30 jours dans son profil (`/api/profile/usage`), les
  administrateurs les statistiques du service (`/api/admin/stats` : taux d'erreur, latence p50/p95, outils,
  dépenses par modèle). Prix intégrés : modèles Claude ; autres modèles via `MODEL_PRICES`.
- **Logs** : une ligne JSON par requête API (avec `X-Request-ID`) et par réponse de l'agent, sans secrets ni
  paramètres d'URL. `/api/health` pour les moniteurs de disponibilité.

## 🔒 Sécurité

- **Session** : cookie `HttpOnly` + `SameSite=Lax` (+ `Secure` en HTTPS), jamais lisible par le JavaScript de
  la page ni placé dans une URL. En base, seul le **hash SHA-256** du jeton est stocké. Les clients API peuvent
  aussi envoyer `Authorization: Bearer`.
- **Mots de passe** : **Argon2id** (les anciens hash PBKDF2 sont convertis à la connexion suivante),
  8 à 128 caractères, mots de passe courants et e-mail/nom refusés.
- **Brute force et abus** (compteurs en base, partagés entre instances serverless) : compte verrouillé 15 min
  après 8 mauvais mots de passe, 30 tentatives de connexion / 15 min par IP, 5 inscriptions / h par IP, et un
  budget par utilisateur pour l'agent, la voix, le TTS, l'upload et les actions sensibles (réponse `429`).
- **OAuth** (Google, GitHub, avec les clients OAuth de l'application uniquement) : le `state` est lié au
  navigateur par un cookie et vérifié au retour ; la popup prévient seulement la page Vasco (même origine) et
  ne transmet aucun jeton ; seules les adresses e-mail vérifiées sont acceptées.
- **CORS** limité à l'origine de l'application (`APP_URL`, plus `CORS_ORIGINS`), requêtes venant d'un autre
  site refusées (CSRF), en-têtes `X-Frame-Options`, `nosniff`, `Referrer-Policy`, `HSTS`.
- **Uploads** : 10 fichiers et 15 Mo par fichier au maximum, corps de requête limité à 25 Mo.
- **`fetch_url` (SSRF)** : seulement http(s) public sur les ports 80/443/8080/8443, sans identifiants ; chaque
  adresse résolue doit être publique (réseaux privés, localhost, métadonnées cloud, CGNAT, IPv4 cachée dans
  IPv6 refusés) et la connexion se fait sur l'adresse vérifiée (pas de DNS rebinding), à chaque redirection.
- **`run_python`** n'est pas un vrai bac à sable : il ne peut être activé (`AGENT_CODE_EXECUTION=true`) que sur
  une installation locale, jamais sur un serveur public.
- **Clés API** : uniquement dans `.env` / les variables Vercel ; `/api/models` dit seulement si une clé est
  configurée ; les messages d'erreur sont nettoyés de toute clé avant d'être envoyés au navigateur.
- Le HTML produit par le modèle est assaini (DOMPurify) avant affichage, et les outils désactivés sont refusés
  à l'exécution, même si le modèle tente de les appeler.

Connexion Google/GitHub en local : ajoutez `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` (et/ou `GITHUB_CLIENT_ID`/
`GITHUB_CLIENT_SECRET`) dans `.env`, avec `http://localhost:8000/api/auth/google/callback` comme URL de redirection.

## Base de données MySQL

Les comptes, sessions, profils, préférences et statistiques sont stockés dans MySQL (base `Vasco`).
Configuration dans `.env` : `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DATABASE`.
Les tables sont créées automatiquement au démarrage (`users`, `sessions`, `user_profiles`, `user_stats`, `user_daily_usage`, `user_activity`, `conversations`).
L'ancien fichier `backend/users_db.json` est importé une seule fois puis renommé en `users_db.migrated.json`.

Les discussions sont synchronisées avec le compte (table `conversations`, `/api/conversations`) : elles suivent
l'utilisateur sur tous ses appareils. Le navigateur garde aussi une copie locale, qui sert hors ligne.

## 🖥️ Interface

- **Streaming SSE robuste** : le serveur envoie un `: ping` toutes les 15 s pendant les étapes silencieuses
  (outils longs) ; le navigateur gère `\r\n`, les trames coupées, la dernière trame sans ligne vide, et détecte
  un flux muet depuis 60 s au lieu d'attendre indéfiniment.
- **Erreurs de connexion** : messages clairs (hors ligne, serveur injoignable, session expirée, 429 avec délai,
  fichiers trop lourds…), bandeau « Hors ligne » et envoi bloqué (le texte reste dans la zone de saisie).
  Une erreur du fournisseur propose « Réessayer » et, si besoin, « Essayer avec Vasco Cloud ».
- **Pendant que l'agent travaille** : étape, nombre d'outils et temps écoulé en direct, `Échap` pour arrêter,
  titre de l'onglet « ⏳ Vasco répond… », annonces pour lecteurs d'écran (`aria-live`).
- **Markdown/HTML du modèle** (`src/lib/markdown.js`, traité comme non fiable) : liste blanche de balises et
  d'attributs (ni `style`, ni formulaires, ni iframes, classes limitées à la coloration du code), images
  externes remplacées par un lien (pas de fuite de données par une URL d'image), boutons « Copier / Aperçu »
  authentifiés par un secret de la page. L'aperçu HTML tourne dans une iframe isolée avec une CSP qui bloque
  les requêtes réseau des scripts.
- **Windows / Linux / macOS** : `npm run dev` trouve le Python du venv sur chaque système (`VASCO_PYTHON` pour
  le forcer), relaie aussi le WebSocket du mode vocal, et arrête le backend qu'il a lancé ; `.gitattributes`
  fixe les fins de ligne. Tests du frontend : `cd react-app; npm test`.

## 🎬 Vidéos IA (reels)

L'outil `create_video` écrit le script ; le navigateur monte la vidéo (gratuit) :

- **Personnage identique d'une scène à l'autre** : une fiche du personnage est générée d'abord, puis chaque
  scène est dessinée à partir d'elle par un modèle qui accepte une image de référence (`klein`, non payant
  chez Pollinations), avec la même graine pour toutes les scènes. Nécessite `POLLINATIONS_API_KEY` et une
  adresse publique (`APP_URL`) : en local, les scènes suivent seulement la description.
- **Moteur d'images Gemini** (`IMAGE_PROVIDER=auto`, modèle `GEMINI_IMAGE_MODEL`, par défaut
  `gemini-2.5-flash-image`) : utilisé dès que `GEMINI_API_KEY` est là, la fiche du personnage lui est envoyée
  comme image de référence (aussi en local). Les images Gemini n'ont **pas de quota gratuit** : il faut activer
  la facturation du projet Google AI. Sans elle (ou quota épuisé), Vasco repasse sur Pollinations et laisse
  Gemini de côté 10 minutes ; `GET /api/admin/stats` → `images` dit quel moteur dessine.
- **Formats 9:16, 16:9 et 1:1** : boutons sous la vidéo (les images du format choisi sont créées à la demande).
- **Transitions** : fondu, glissement, zoom, volet, passage au noir (variées par défaut).
- **Musique de fond** générée dans le navigateur (Web Audio, donc libre de droits) : calme, entraînante,
  épique, mystère ou aucune ; baissée automatiquement pendant la voix, avec fondu au début et à la fin.
- **Sous-titres synchronisés** : la voix (edge-tts) donne l'instant de chaque mot (`/api/tts` avec
  `timed: true`) ; les mots s'affichent au moment où ils sont prononcés.
- **Export MP4** : WebCodecs + `mp4-muxer` (H.264 + AAC, index en tête comme `ffmpeg -movflags +faststart`),
  plus rapide que le temps réel ; sinon enregistrement pendant la lecture (MediaRecorder). FFmpeg n'est pas
  utilisé : sur Vercel les envois sont limités à 4,5 Mo et le temps de calcul est court, et sa version
  WebAssembly pèse ~30 Mo et encode plusieurs fois plus lentement que WebCodecs.
- **Stockage cloud** (facultatif) : bouton « Enregistrer en ligne » quand un stockage compatible S3 est
  configuré (Cloudflare R2 : 10 Go gratuits). Le fichier part directement du navigateur vers le bucket
  (URL présignée, 15 min) ; liens de lecture présignés 24 h ; suppression avec le compte.
  Variables : `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION` (`auto`
  pour R2), `S3_PUBLIC_BASE_URL` (facultatif). Le bucket doit autoriser `PUT` et `GET` depuis l'origine de
  l'application (règle CORS).
- **Image vers vidéo (animation réelle)** : tous les modèles vidéo de Pollinations (Wan, Seedance, Kling,
  Veo…) sont payants ; ils ne sont pas branchés pour ne pas dépenser de crédit sans accord.

## 🗄️ Base de données : migrations, pool, sauvegardes

- **Migrations versionnées** (`backend/migrations.py`, table `schema_migrations`) : appliquées au démarrage,
  une seule fois chacune, sous verrou (plusieurs instances serverless peuvent démarrer ensemble ; sur
  PostgreSQL dans une seule transaction, compatible avec le pooler de Neon). Ne jamais modifier une migration
  déjà appliquée : en ajouter une nouvelle.
  `python -m backend.migrations status` / `python -m backend.migrations up`
- **Pool de connexions** (`DB_POOL_SIZE`, 10) : une connexion n'est vérifiée que si elle est restée inactive
  plus de 30 s, recyclée après 30 min, et une requête qui tombe sur une connexion morte est rejouée une fois
  sur une nouvelle. Requêtes limitées à 30 s (sur Neon derrière le pooler : réglage du rôle, migration 5).
  Statistiques dans `/api/admin/stats`. Au démarrage d'une instance, une seule lecture suffit quand le schéma
  est déjà à jour (pas de verrou).
- **Entretien automatique** (au plus une fois par heure, via `/api/health`) : sessions expirées, états OAuth,
  compteurs, réponses restées « en cours » après la mort d'une instance, rétention (réponses 180 jours,
  journal d'activité 1 an).
- **Sauvegardes** (`backend/backup.py`) : export logique portable MySQL ⇄ PostgreSQL, chiffré
  (`BACKUP_ENCRYPTION_KEY`), restauration complète ou rien :
  ```powershell
  python -m backend.backup key                                   # nouvelle clé (à garder précieusement)
  python -m backend.backup export --out vasco.vbak               # chiffré
  python -m backend.backup export --out vasco.jsonl.gz --plain   # copie locale non chiffrée
  python -m backend.backup restore --in vasco.vbak --replace
  ```
  Chaque nuit, `.github/workflows/backup.yml` sauvegarde la base de production (secrets `BACKUP_DATABASE_URL`
  et `BACKUP_ENCRYPTION_KEY`) et garde 14 jours de fichiers chiffrés. Neon garde en plus son propre historique
  (restauration à un instant donné).
- **MySQL et PostgreSQL** : toute la suite de tests tourne sur les deux en CI
  (`VASCO_TEST_DATABASE_URL=postgresql://…` pour lancer la version PostgreSQL en local).

## ✅ Tests et déploiement

```powershell
python -m pytest tests -q              # toute la suite (base MySQL "vasco_test"), sans réseau
python -m pytest tests -q --cov=backend   # + couverture (minimum 70 % en CI)
cd react-app; npm test                 # frontend : flux SSE, synchro, markdown, vidéo, envois
powershell -ExecutionPolicy Bypass -File deploy.ps1   # tests + build + Vercel + vérification du site en ligne
python scripts/smoke_test.py https://vasco-omega.vercel.app   # vérifie un site déployé (lecture seule)
```

| Type | Où | Ce qui est vérifié |
|---|---|---|
| Unitaires | `test_units.py`, `test_tools.py`, `test_hosting.py`… | darija, voix, recherche web, images, fichiers PDF/Word, limites |
| Intégration | `test_integration.py` | parcours complet : inscription → profil → fichiers → agent avec outil → synchro → reconnexion |
| Authentification | `test_auth.py`, `test_auth_flows.py` | Google/GitHub OAuth (API simulées), device flow, e-mail non vérifié, sessions, mot de passe, suppression |
| Fournisseurs IA | `test_providers.py` | OpenAI, DeepSeek, OpenRouter, Ollama, Vasco Cloud, Gemini, Claude : flux, appels d'outils, erreurs, replis |
| Appels d'outils | `test_agent_tools.py`, `test_agent_runtime.py` | recherche, lecture de pages (SSRF), calculatrice, Python isolé, délais, quotas, parallélisme |
| Sécurité | `test_security.py`, `test_security_policy.py` | **chaque route** exige une session sauf liste publique, isolation entre comptes, injections, en-têtes |
| Charge | `test_concurrency.py`, `scripts/load_test.py` | limites exactes en parallèle, pool borné, inscriptions simultanées ; 30 utilisateurs, p95 < 1 s |
| Déploiement | `test_deployment.py`, `scripts/smoke_test.py`, `scripts/e2e_browser.py` | `vercel.json`, fichiers envoyés, dépendances, réglages documentés, CI ; site en ligne ; navigateur réel |

Les tests n'utilisent jamais Internet (`conftest.py` bloque toute connexion sortante) : les API externes sont
simulées (`tests/fakes.py`), et l'IA du test navigateur est `scripts/fake_llm.py`.

GitHub Actions :
- **CI** (`ci.yml`, à chaque push) : lint rapide (erreurs de syntaxe, noms inconnus), tests sur MySQL **et**
  PostgreSQL, smoke test sur un serveur local, tests et build du frontend. Un nouveau push annule l'ancien run.
- **Deploy** (`deploy.yml`, lancé à la main) : la CI complète puis `vercel deploy --prod` et le smoke test.
  Secrets `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`. En cas d'échec : `vercel rollback --yes`.
- **Uptime** (`monitor.yml`, toutes les 30 min) : smoke test de la production ; un échec envoie un e-mail.
- **Database backup** (`backup.yml`, chaque nuit).

## ⚡ Hébergement serverless (Vercel) et performances

- **`vercel.json`** : durée max 300 s, région `iad1` (à côté de la base Neon us-east-1), fichiers
  `/static/assets/*` servis par le CDN avec un cache d'un an (noms avec hash) ; `index.html` jamais en cache.
- **Limites de Vercel** (`backend/hosting.py`) : toutes les attentes restent sous la durée max (agent 240 s,
  images 150 s, toute autre requête API 285 s → erreur JSON 504 lisible au lieu de la page de Vercel).
  Requêtes et réponses limitées à 4,5 Mo : les photos sont réduites dans le navigateur puis par le serveur
  (≤ 2048 px, ≤ 900 Ko), chaque fichier part dans sa propre requête, un fichier trop gros est refusé avant
  l'envoi avec la raison ; la liste des discussions est envoyée en flux (pas de limite de taille) et seules
  les discussions modifiées depuis la dernière synchronisation sont redemandées (`?since=`).
- **Démarrage à froid** : les bibliothèques lourdes (synthèse vocale, PDF, Word, HTML) ne sont chargées qu'au
  premier usage ; le frontend est découpé (React, bibliothèques, application, lecteur vidéo chargé seulement
  quand une vidéo s'affiche).
- **Suivi des erreurs** (`backend/monitoring.py`) : erreurs du serveur, de l'agent et du navigateur (erreurs
  non gérées, écrans plantés : `ErrorBoundary`) regroupées dans la table `error_events`, sans secrets.
  Administrateurs : `GET /api/admin/errors`, `POST /api/admin/errors/<id>/resolve`. Avec `ALERT_WEBHOOK_URL`
  (Discord, Slack…), un message à la première occurrence, au retour d'une erreur résolue et à 10/100/1000.

## 🛟 Services gratuits et replis

- **Vasco Cloud** utilise l'API Pollinations avec clé (`POLLINATIONS_API_KEY`). Si la clé ne marche plus (pollen
  épuisé, clé révoquée, panne), il bascule seul sur l'API gratuite sans clé (historique raccourci, plus lent),
  puis sur un moteur de secours.
- **Images / vidéos** : même repli, clé puis API anonyme (une image toutes les ~45 s).
