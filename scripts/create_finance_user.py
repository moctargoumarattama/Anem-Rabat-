#!/usr/bin/env python3
"""Script CLI sécurisé pour créer ou réinitialiser un compte Trésorerie ANEM Rabat.

Usage (sur le serveur Ubuntu, depuis la racine du dépôt) :
    ./.venv/bin/python scripts/create_finance_user.py
    ./.venv/bin/python scripts/create_finance_user.py --username tresoriere --full-name "Prénom Nom" --role tresoriere
    ./.venv/bin/python scripts/create_finance_user.py --username tresoriere --reset

Le mot de passe est toujours saisi de manière masquée via getpass (minimum 12 caractères),
jamais passé en argument de ligne de commande.
"""

from __future__ import annotations

import argparse
import getpass
import hmac
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database import db_session, init_db
from finance import (
    FINANCE_ROLES,
    MIN_FINANCE_PASSWORD_LEN,
    create_finance_user,
    get_finance_user_by_username,
    make_actor,
    normalize_finance_username,
    reset_finance_user_password,
    set_finance_user_active,
)


def _prompt_password() -> str:
    while True:
        pw1 = getpass.getpass(f"Mot de passe (min. {MIN_FINANCE_PASSWORD_LEN} caractères) : ")
        if len(pw1) < MIN_FINANCE_PASSWORD_LEN:
            print(f"Erreur : minimum {MIN_FINANCE_PASSWORD_LEN} caractères requis.", file=sys.stderr)
            continue
        pw2 = getpass.getpass("Confirmez le mot de passe : ")
        if not hmac.compare_digest(pw1, pw2):
            print("Erreur : les deux mots de passe ne correspondent pas.", file=sys.stderr)
            continue
        return pw1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Créer ou réinitialiser un compte Trésorerie ANEM Rabat (saisie mot de passe via getpass)."
    )
    parser.add_argument("--username", help="Identifiant de connexion (ex: tresoriere)")
    parser.add_argument("--full-name", help="Nom complet du titulaire")
    parser.add_argument(
        "--role",
        choices=list(FINANCE_ROLES),
        default="",
        help="Rôle du compte (tresoriere, lecture ou admin)",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Réinitialiser le mot de passe d'un compte existant (et le réactiver si besoin).",
    )
    args = parser.parse_args()

    init_db()
    cli_actor = make_actor(0, "cli-admin", "Administration Serveur (CLI)", "admin")

    raw_user = args.username or input("Identifiant trésorerie (ex. tresoriere) : ").strip()
    try:
        username = normalize_finance_username(raw_user)
    except ValueError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1

    with db_session() as conn:
        existing = get_finance_user_by_username(conn, username)

        if existing:
            if not args.reset:
                ans = input(
                    f"Le compte « {username} » ({existing['full_name']}, rôle={existing['role']}) existe déjà. "
                    "Réinitialiser son mot de passe ? [o/N] : "
                ).strip().lower()
                if ans not in ("o", "oui", "y", "yes"):
                    print("Opération annulée.")
                    return 0
            new_pw = _prompt_password()
            reset_finance_user_password(
                conn,
                user_id=int(existing["id"]),
                new_password=new_pw,
                actor=cli_actor,
                ip_address="cli-local",
            )
            if int(existing["is_active"]) != 1:
                set_finance_user_active(
                    conn,
                    user_id=int(existing["id"]),
                    is_active=True,
                    actor=cli_actor,
                    ip_address="cli-local",
                )
            print(f"OK : mot de passe réinitialisé pour « {username} » (compte actif).")
            return 0

        if args.reset:
            print(f"Erreur : aucun compte trouvé avec l'identifiant « {username} ».", file=sys.stderr)
            return 1

        full_name = (args.full_name or input("Nom complet (ex. Prénom Nom) : ")).strip()
        if len(full_name) < 2:
            print("Erreur : nom complet requis.", file=sys.stderr)
            return 1

        role = args.role
        if not role:
            role_in = input("Rôle [tresoriere / lecture / admin] (défaut: tresoriere) : ").strip().lower()
            role = role_in or "tresoriere"
        if role not in FINANCE_ROLES:
            print(f"Erreur : rôle invalide ({', '.join(FINANCE_ROLES)}).", file=sys.stderr)
            return 1

        password = _prompt_password()
        try:
            uid = create_finance_user(
                conn,
                username=username,
                full_name=full_name,
                role=role,
                password=password,
                actor=cli_actor,
                ip_address="cli-local",
            )
        except ValueError as exc:
            print(f"Erreur : {exc}", file=sys.stderr)
            return 1

    print(f"OK : compte Trésorerie #{uid} « {username} » créé (rôle={role}).")
    print("Connexion sur : /tresorerie/login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
