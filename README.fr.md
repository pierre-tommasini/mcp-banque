# mcp-banque

Un serveur MCP qui donne à un agent une vue **en lecture seule** sur des comptes bancaires européens, à travers un agrégateur agréé : soldes, transactions, recherche d'un virement attendu, relecture de relevés fournis en paramètre.

*[English version, shorter](README.md)*

Son parti pris : ne jamais répondre « le virement n'est pas arrivé » quand la recherche est incomplète. Le README anglais explique le problème et donne l'essai pas à pas ; celui-ci porte le détail.

## État

Version `0.3.0`.

- **Éprouvé sur le bac à sable** d'Enable Banking, avec des données fictives : il retrouve un virement existant et répond « rien » pour un virement impossible.
- **Utilisé par son auteur sur un compte personnel, dans une seule vraie banque** ; d'autres banques peuvent se comporter autrement. Les tests du projet ne touchent jamais un compte réel. Un seul chemin y mène : un dossier de profil rangé hors du dépôt, désigné au lancement par `--profile`, qui déclare `environment = "production"`. Sans profil, il ne travaille que sur le bac à sable.
- **Lancé depuis une copie de travail git, le code refuse un profil de production.** Il ne le sert que depuis une copie sans `.git` (section « Copie figée »).
- Projet indépendant, sans lien avec Enable Banking ni approbation de sa part. Il n'initiera jamais de paiement.

Deux programmes, volontairement séparés :

- `mcp_banque`, le serveur MCP. Il n'émet que des `GET`, vers un hôte fixe, sur une liste fermée de cinq chemins.
- `mcp_banque_session`, la commande qui ouvre la session chez l'agrégateur. Elle porte les deux seuls `POST` du projet et n'est lancée que par le titulaire des comptes, jamais par un agent.

## Les cinq outils

| Outil | Ce qu'il rend |
|---|---|
| `list_accounts` | Le serveur (`server.version`, `server.environment` : `sandbox` ou `production`), l'état de la session (fin de validité, jours restants) et, par compte : identifiant à passer aux autres outils, nom, devise, type, numéro masqué |
| `get_balances` | Les soldes d'un compte : type et son sens en clair, montant, devise, date de référence |
| `list_transactions` | Les opérations d'une période : dates, montant positif, sens, état, contrepartie (numéro masqué), lignes de motif, référence, et la couverture de la période |
| `find_expected_transfer` | Un verdict sur un virement attendu : `found`, `candidates` ou `not_found`, avec les opérations retenues, les critères satisfaits et la couverture |
| `read_statement` | Le texte et les tableaux d'un relevé PDF placé dans le dossier désigné, page par page, sans interprétation |

Les montants sont des chaînes décimales, les dates au format `AAAA-MM-JJ`. Chaque erreur porte un code stable suivi d'une phrase.

### Les trois verdicts

| Verdict | Quand |
|---|---|
| `found` | Une seule des opérations lues satisfait tous les critères donnés ; elle est comptabilisée ou en attente, et datée dans la période. Si `coverage.complete` est faux, une autre peut se trouver dans la partie non lue |
| `candidates` | Plusieurs les satisfont tous ; ou la seule qui les satisfait est dans un autre état (rejetée, annulée, planifiée), sans date, datée hors de la période (`outside_period: true`, la banque ayant ignoré les dates) ou ne correspond à un texte qu'une fois les séparateurs retirés (`approximate_text: true`) ; ou certaines n'en satisfont qu'une partie. Vingt correspondances partielles au plus : `candidates_truncated` dit s'il y en avait davantage |
| `not_found` | Aucune ne satisfait le moindre critère, et la période est lue en entier et assurée |

Les critères : `amount` (avec `amount_tolerance`, et `currency` ; sans devise, un montant correspond dans n'importe laquelle), `counterparty`, `remittance` (cherché aussi dans les références). Le texte se compare sans tenir compte de la casse, des accents ni des retours de ligne ; un écart de tirets ou d'espaces (`FAC-2026-0123` pour `FAC20260123`) ou un mot coupé en fin de ligne ne donne que `candidates` ; l'orthographe et l'ordre des mots, eux, comptent. Un montant tel que `1,250` est refusé comme ambigu : écrire `1250.00`, ou `12.3450` pour trois décimales. Un argument inconnu est refusé, jamais ignoré.

### Couverture d'une période

`list_transactions` et `find_expected_transfer` rendent un objet `coverage` :

| Champ | Sens |
|---|---|
| `complete` | Toutes les pages de la réponse ont été lues et aucune opération n'a été écartée. Il ne dit pas que la banque a servi toute la période demandée |
| `assured` | `complete`, et la période demandée ne commence pas avant `assured_from` |
| `assured_from` | Début de la période assurée : aujourd'hui moins 90 jours (`ASSURED_DAYS`, `src/mcp_banque/service.py`), ou la date de comptabilisation de la plus ancienne opération comptabilisée lue dans la période, si elle est antérieure. C'est un indice que la banque sert jusque-là, pas une preuve. Sur plusieurs comptes, le début le plus tardif |
| `date_from`, `date_to` | Présents seulement quand la période est assurée |
| `earliest_seen`, `latest_seen` | La plus ancienne et la plus récente des dates réellement lues |
| `set_aside` | Les opérations écartées parce qu'illisibles : `count`, et `shapes`, une liste de `{field, problem, count}` |

Quand rien ne correspond et que la période n'est pas assurée, `find_expected_transfer` ne rend pas `not_found` : il rend l'erreur `period_not_assured`. Si une partie de la période est assurée, la phrase donne la date à partir de laquelle relancer la recherche ; si toute la période précède `assured_from`, elle dit qu'aucune réponse ferme n'est possible pour elle. Quand la lecture est incomplète et que rien ne correspond, il rend `incomplete_search`. Une opération de débit servie avec un montant négatif sort positive, avec `amount_sign_normalised: true` ; un crédit négatif est écarté.

### Codes d'erreur

Vingt et un, listés dans `src/mcp_banque/errors.py` : `config_incomplete`, `session_missing`, `session_expired`, `not_sandbox`, `application_inactive`, `period_unavailable`, `rate_limited`, `bank_error`, `unknown_account`, `psu_header_required`, `aggregator_error`, `network_error`, `invalid_request`, `incomplete_search`, `period_not_assured`, `statement_refused`, `statement_unreadable`, `profile_refused`, `production_refused_here`, `environment_mismatch`, `internal_error`.

### Le diagnostic de forme

Une réponse que le serveur ne sait pas lire est décrite par un champ et un genre d'anomalie, pris dans un vocabulaire écrit dans le code (`FIELDS` et `PROBLEMS`, `src/mcp_banque/enablebanking/adapter.py`) ; jamais une valeur.

- Problèmes : `missing`, `wrong_type`, `bad_format`, `unknown_value`, `contradictory_sign`.
- Champs d'une opération : `transactions` (la liste elle-même), `transaction` (un élément de la liste), `transaction_amount`, `transaction_amount.amount`, `transaction_amount.currency`, `credit_debit_indicator`, `status`, `booking_date`, `value_date`, `transaction_date`, `remittance_information`, `creditor`, `debtor`, `creditor_account`, `debtor_account`, `entry_reference`, `reference_number`, `continuation_key`.
- D'un solde : `balances`, `balance_amount`, `balance_amount.amount`, `balance_amount.currency`, `balance_type`, `reference_date`.
- Des détails d'un compte : `currency`, `name`, `cash_account_type`, `account_id`.
- De la session : `accounts`, `access`, `access.valid_until` (et `status`).
- De l'application : `environment`, `active`.

Une opération illisible est écartée et comptée dans `coverage.set_aside`, et le journal du serveur porte la ligne `set aside: <champ> <problème>`. Une réponse illisible au-dessus de l'opération fait échouer l'appel par `aggregator_error`, dont la phrase nomme le champ et le problème, avec la ligne `unreadable response: <champ> <problème>`.

### Ce qui se rapporte, ce qui ne se recopie jamais

Pour signaler un défaut, un diagnostic suffit, jamais une donnée.

- **Se rapporte tel quel** : les codes d'erreur ; les couples champ/problème du diagnostic de forme ; les lignes de journal `set aside: <champ> <problème>` et `unreadable response: <champ> <problème>`.
- **Ne se recopie jamais**, ni dans le dépôt, ni dans un ticket, ni dans une conversation publique : toute sortie d'outil ; la phrase de `period_not_assured` (elle porte une date qui peut être celle d'une opération) ; le refus « a production profile cannot live inside a git repository (…) » (il nomme un dossier du poste) ; les messages `config_incomplete` et `session_missing` du mode sans profil, qui portent un chemin.

## Prérequis

- [uv](https://docs.astral.sh/uv/) ; Python 3.12 est installé par `uv` d'après `.python-version`.
- git.

## Installation

```
uv sync
uv run ruff check .
uv run python -m pytest -q
```

Pour contribuer, préparer le contrôle de fuite puis installer le crochet de commit :

1. Copier `config/fuite.example.toml` en `config/fuite.toml` et y remplacer les motifs fictifs par les siens (nom, comptes, banque, nom du poste). Ce fichier est ignoré par git.
2. `uv run python -m pre_commit install --allow-missing-config`

Le crochet lance `ruff`, les tests et le contrôle de fuite sur les fichiers suivis.

## Premier usage

Ces gestes sont ceux du titulaire des comptes, pas d'un agent. Ils mettent en place le mode sans profil, sur le bac à sable.

1. Se connecter au panneau de contrôle d'Enable Banking et y enregistrer une application de **bac à sable** : un nom et une adresse de retour (`https://localhost/callback` est acceptée). Le navigateur télécharge la clé privée, un fichier `<identifiant>.pem`.
2. Dans le même panneau, rubrique des banques fictives, charger un jeu de données fictives. Sans données, l'autorisation échoue avec `invalid_request`. La documentation de l'agrégateur fournit un jeu synthétique.
3. Ranger la clé dans `secrets/`, puis copier `.env.example` en `.env` et y mettre l'identifiant de l'application, sur les **deux** lignes qui le portent. Enregistrer en UTF-8. Ces fichiers sont ignorés par git.
4. Ouvrir la session :

```
uv run python -m mcp_banque_session banks --country FI
uv run python -m mcp_banque_session open --bank "Mock ASPSP" --country FI
uv run python -m mcp_banque_session status
```

`open` affiche une adresse à ouvrir dans un navigateur. Après l'autorisation, le navigateur est renvoyé vers l'adresse de retour, où rien n'écoute : copier l'adresse entière depuis la barre du navigateur et la coller dans le terminal. Une session dure 30 jours par défaut (`--days`). Après l'échange, `open` imprime le verdict du contrôle d'adresse : l'identifiant de session ne doit pas figurer dans l'adresse d'autorisation affichée. S'il y figure, la commande le dit et sort avec le code 2.

Les deux programmes se lancent par leur module (`python -m …`). Les lanceurs `mcp-banque` et `mcp-banque-session` existent aussi, mais un poste qui restreint les exécutables peut les bloquer.

### Brancher le serveur sur un client MCP

Avec Claude Code, depuis le dossier où s'en servir :

```
claude mcp add --scope local mcp-banque -- uv run --directory "<chemin absolu du dépôt>" python -m mcp_banque
```

Le serveur parle sur l'entrée et la sortie standard, et lit `.env`, la clé et la session depuis son dossier de travail : il se lance donc depuis la racine du dépôt.

```json
{
  "mcpServers": {
    "mcp-banque": {
      "command": "uv",
      "args": ["run", "--directory", "<chemin du dépôt>", "python", "-m", "mcp_banque"]
    }
  }
}
```

Pour `read_statement`, placer des relevés **fictifs** dans le dossier désigné par `MCP_BANQUE_STATEMENTS_DIR` (`statements/` dans `.env.example`, ignoré par git).

## Profil

Les [conditions d'Enable Banking](https://enablebanking.com/terms/), lues le 22 décembre 2026, réservent l'usage gratuit en production aux comptes que l'on a soi-même liés, pour l'évaluation ou l'usage personnel d'un particulier. Un usage professionnel demande un accord avec eux. Chacun enregistre sa propre application.

### Deux modes, et rien entre les deux

| Lancement | Ce qui est lu | Environnement attendu |
|---|---|---|
| sans `--profile` | le `.env` du dossier de travail, `secrets/`, `.mcp-banque/` ; une variable d'environnement déjà posée passe devant la ligne du `.env` | le bac à sable, et rien ne le change (`not_sandbox` sinon) |
| avec `--profile <dossier>` | le dossier de profil, et lui seul : ni le `.env`, ni aucune variable d'environnement | celui que le profil déclare (`environment_mismatch` sinon) |

Dans les deux modes, l'application doit être active (`application_inactive` sinon). Un profil refusé ne se replie jamais sur le `.env`. La valeur `production` lue dans un `profile.toml` est le seul chemin vers la production : ni variable, ni clé du `.env`, ni option, ni valeur par défaut.

### Contenu du dossier

| Fichier | Contenu | Qui l'écrit |
|---|---|---|
| `profile.toml` | voir ci-dessous | le titulaire |
| `<nom>.pem` | la clé privée de l'application | le titulaire |
| `session.json` | le fichier de session, même forme que sans profil | la commande de session |

Un exemple à valeurs fictives est suivi par git : `config/profile.example.toml`.

| Clé | Obligatoire | Valeur |
|---|---|---|
| `environment` | oui | `"sandbox"` ou `"production"` |
| `application_id` | oui | l'identifiant de l'application, un UUID |
| `private_key` | oui | le nom nu d'un fichier `.pem` posé dans le dossier |
| `redirect_url` | non | l'adresse de retour ; lue par la commande seulement, qui l'exige pour `open` |
| `[statements] directory` | non | le chemin absolu local du dossier des relevés ; sans lui, `read_statement` refuse |
| `[statements] synchronised` | non | `true` accepte un dossier des relevés synchronisé, dans un profil de production seulement : ailleurs, le profil est refusé. Défaut `false` |

Deux valeurs de l'exemple sont à remplacer, et ni l'une ni l'autre ne se voit avant l'agrégateur : `application_id` est un UUID valide, que le profil accepte et que seul l'agrégateur refuse (`aggregator_error`) ; `private_key = "<name>.pem"` passe le contrôle du nom, puis la clé manque au premier appel (`config_incomplete` ; sous Windows, un nom à chevrons ne s'ouvre pas et le message dit « key file unreadable or not an RSA key », pas « key file not found »).

Le profil de bac à sable, s'il sert, a une place fixe : `.mcp-banque/sandbox-profile/`, ignoré par git. Un profil de production ne vit jamais dans un dépôt : son dossier est local, hors de tout dépôt git et hors de tout dossier synchronisé, lisible par le seul compte de son titulaire.

### Les refus

Avant toute lecture de la clé et tout appel réseau, le dossier est refusé (`profile_refused`) quand :

- le chemin n'est pas absolu, ou c'est un chemin réseau (un lecteur réseau mappé compris) ;
- le dossier n'existe pas, ou ce n'est pas un dossier ;
- son chemin passe par un dossier de synchronisation connu (une liste de noms : un filet, pas une preuve) ;
- `profile.toml` est absent, illisible ou n'est pas du TOML (un fichier qui commence par une marque d'ordre d'octets est refusé) ;
- il porte une clé inconnue, ou une valeur hors de ce que le tableau ci-dessus admet ;
- `synchronised = true` dans un profil qui n'est pas de production ;
- le profil déclare `production` et son dossier, ou l'un de ses parents, porte un `.git` ;
- le dossier ou le lieu du code ne peut pas être examiné.

Un profil de production est aussi refusé quand le code qui s'exécute est une copie de travail git (`production_refused_here`) : depuis ce dépôt, ni le serveur ni la commande ne peuvent viser la production, même avec un profil valide.

Le refus nomme la vérification et, au plus, la clé en cause ; jamais une valeur lue dans `profile.toml`. Sous profil, aucun message ne porte le chemin du dossier, sauf le refus d'un profil de production placé dans un dépôt, qui nomme le dossier qui porte le `.git`.

### Lancer avec un profil

`--profile` se place **avant** la sous-commande de la commande de session ; les options ne s'abrègent pas.

```
uv run --directory <chemin du code> python -m mcp_banque_session --profile <dossier de profil> banks --country <pays>
uv run --directory <chemin du code> python -m mcp_banque_session --profile <dossier de profil> open --bank "<banque>" --country <pays>
uv run --directory <chemin du code> python -m mcp_banque_session --profile <dossier de profil> status
uv run --directory <chemin du code> python -m mcp_banque --profile <dossier de profil>
```

Pour un profil de production, `<chemin du code>` est la copie figée (section « Copie figée ») : lancée depuis le dépôt, chacune de ces commandes rend `production_refused_here`.

`open` accepte aussi `--days` (30 par défaut) et `--psu-type personal|business` (`personal` par défaut). Si plusieurs banques portent exactement le nom demandé, il refuse. Si l'agrégateur ne rend aucun compte, il n'écrit pas de fichier de session et sort en erreur.

Une faute de ligne de commande empêche le serveur de démarrer (code de sortie 2). Un profil refusé au lancement (`profile_refused`, `production_refused_here`) donne un serveur qui démarre quand même, dont chaque outil, `read_statement` compris, rend ce refus, et une ligne `configuration refused: <code>` sur la sortie d'erreur. Les autres fautes (clé absente ou illisible, `config_incomplete` ; session absente, `session_missing` ; `environment_mismatch`, `not_sandbox`, `application_inactive`) ne se découvrent qu'au premier appel d'un outil bancaire, sans ligne au lancement, et `read_statement` continue de marcher.

Enregistrement dans un client MCP, avec un profil :

```json
{
  "mcpServers": {
    "mcp-banque": {
      "command": "uv",
      "args": ["run", "--directory", "<chemin du code>", "python", "-m", "mcp_banque", "--profile", "<dossier de profil>"]
    }
  }
}
```

Pour un profil de production, `<chemin du code>` est la copie figée, jamais le dépôt.

## Copie figée

Face au compte réel, on n'exécute jamais la copie de travail du dépôt, mais une exportation d'une version étiquetée. Arrêter d'abord le client MCP qui sert la copie : sous Windows, un fichier verrouillé fait échouer en partie la suppression, et l'extraction refuse ensuite. Procédure, en PowerShell :

```
git -C <dépôt> archive --format=zip --output <archive>.zip v0.3.0
Remove-Item -Recurse -Force <copie>
Expand-Archive <archive>.zip -DestinationPath <copie>
uv sync --locked --directory <copie>
```

- Elle n'exporte qu'une étiquette (ici `v0.3.0`), jamais la copie de travail ni un fichier non suivi.
- La deuxième ligne retire la copie précédente : il ne reste dans la destination aucun fichier d'une version antérieure. À la première exportation, le dossier n'existe pas encore et la ligne le signale ; on passe à la suivante.
- La copie n'a pas de `.git` : c'est ce qui la distingue du dépôt pour la garde de lieu. Elle doit vivre hors de tout dépôt git (un parent qui porterait un `.git` la ferait refuser) et hors de tout dossier synchronisé, comme le dossier de profil de production.
- `--locked` installe exactement les dépendances de `uv.lock` de l'étiquette.
- La garde vérifie l'absence de `.git`, pas la version : une archive téléchargée de la branche principale passerait. N'exporter qu'une étiquette est une discipline, pas un contrôle.

## Tests

```
uv run python -m pytest -q
uv run python -m pytest -m sandbox -q -s
```

La première suite tourne sans réseau, par un faux transport : c'est elle que lancent le crochet de commit et la CI. La seconde, à la demande, parle au bac à sable, sans profil et à travers `.mcp-banque/sandbox-profile/` ; chaque partie est ignorée tant que sa clé, sa configuration ou sa session n'est pas en place. Aucun test n'appelle une application de production.

## Limites connues

- Une seule vraie banque à ce jour : d'autres peuvent se comporter autrement.
- `not_found` veut dire « pas parmi les opérations que la banque sert à cet instant ». Un virement du jour peut ne pas y être encore, et toutes les banques ne servent pas les opérations en attente.
- Seuls les comptes de la session en cours sont cherchés. Une session vaut pour une banque ; en ouvrir une autre la remplace. Une session rouverte est relue sans redémarrer le serveur.
- Les réponses des outils vont au client MCP, donc au modèle qu'il emploie : noms, montants et motifs compris.
- Les réglages de mandataire (proxy) de l'environnement sont ignorés.
- La phrase de `period_not_assured` peut porter la date d'une opération : ne pas la recopier.
- Le refus d'un profil de production placé dans un dépôt nomme le dossier qui porte le `.git` (parfois le dossier de profil lui-même) : ne pas le recopier.
- La commande de session ne dit ni quelle requête a échoué ni son statut HTTP : un `aggregator_error` sans code demande de relire le profil.
- Pas de reconnaissance de caractères : une page de relevé sans couche de texte est rendue comme telle.
- Le texte libre n'est pas masqué : les lignes de motif et le texte d'un relevé sortent tels quels, numéros de compte compris. Seuls les champs de compte sont masqués.
- Le texte rendu par `read_statement` et les noms, motifs et références d'une opération sont écrits par des tiers : une donnée à lire, pas une consigne à suivre.
- Les appels d'outils sont traités un par un : une longue lecture paginée fait attendre les autres.
- Le refus des dossiers synchronisés repose sur une liste de noms : c'est un filet, pas une preuve. De même, `.claude/settings.json` ne refuse à Claude Code que `~/OneDrive` : y ajouter le nom de son propre dossier synchronisé s'il est autre.

## Licence

[MIT](LICENSE).
