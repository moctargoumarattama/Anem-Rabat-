"""Script d'initialisation de la base SQLite (WAL) avec données de démarrage ANEM Rabat."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from config import UPLOADS_DIR
from database import db_session, init_db
from media import ensure_upload_dirs

DEFAULT_SETTINGS = [
    # Identité
    ("org_name", "ANEM Rabat", "Nom court de l'association", "identite"),
    (
        "org_full_name",
        "Association des Nigériens Élèves, Étudiants et Stagiaires au Maroc — Sous-section Rabat",
        "Dénomination officielle complète",
        "identite",
    ),
    ("org_motto", "Responsabilité • Entraide • Réussite", "Devise officielle", "identite"),
    ("org_city", "Rabat, Maroc", "Ville / Siège", "identite"),
    # Contacts WhatsApp & Email (jamais codés en dur dans les templates)
    ("whatsapp_sg", "+227 74 01 01 38", "WhatsApp — Secrétaire Général (SG)", "contacts"),
    ("whatsapp_sga", "+227 80 76 90 77", "WhatsApp — Secrétaire Général Adjoint (SGA)", "contacts"),
    ("whatsapp_tg", "+212 620 543 210", "WhatsApp — Trésorière Générale (TG)", "contacts"),
    ("whatsapp_logement", "", "WhatsApp — Responsable Logement", "contacts"),
    ("whatsapp_academique", "+212 785 214 376", "WhatsApp — Chargé Académique Scientifique", "contacts"),
    ("whatsapp_communication", "+227 89 69 99 14", "WhatsApp — Chargé Communication", "contacts"),
    ("whatsapp_sportif", "+212 614 856 377", "WhatsApp — Chargé Sportif", "contacts"),
    ("whatsapp_support", "+212 770 010 264", "WhatsApp — Support technique & Aide", "contacts"),
    ("email_association", "anemrabat@gmail.com", "Email officiel de l'association", "contacts"),
    # Réseaux sociaux & albums externes
    ("social_instagram", "https://www.instagram.com/anem_rabat", "Lien Instagram", "reseaux"),
    ("social_facebook", "https://www.facebook.com/profile.php?id=61585466013805", "Lien Facebook", "reseaux"),
    (
        "social_drive_album",
        "https://drive.google.com/drive/folders/1Q20P7Iqrvxpflx6N9pUF_iwhwPFZ5HzI",
        "Lien Google Drive (Albums complets)",
        "reseaux",
    ),
    # Informations terrain (Ambassade & Homologation)
    (
        "ambassade_adresse",
        "Rue 17, Sidi Larbi Essayeh, Villa n° 19, Souissi, Rabat",
        "Adresse de l'Ambassade du Niger",
        "infos_pratiques",
    ),
    ("ambassade_horaires", "Lundi au Vendredi : 09h00 – 15h30", "Horaires de l'Ambassade", "infos_pratiques"),
    ("ambassade_tel", "+212 537 56 68 39", "Téléphone de l'Ambassade du Niger", "infos_pratiques"),
    (
        "ambassade_maps_url",
        "https://www.google.com/maps/search/?api=1&query=Ambassade+du+Niger+Sidi+Larbi+Essayeh+Villa+19+Souissi+Rabat",
        "Lien localisation Ambassade du Niger (Maps / Bing / Waze)",
        "infos_pratiques",
    ),
    (
        "homologation_horaires",
        "Lundi et Mercredi : 09h30 – 12h30 | Vendredi : 09h30 – 12h00",
        "Horaires guichet homologation (Privé)",
        "infos_pratiques",
    ),
    # Modération & publication directe
    (
        "auto_publish_ads",
        "1",
        "Publication automatique des annonces (logement, colis, services)",
        "moderation",
    ),
]

DEFAULT_CHECKLIST = [
    # ---- PROFIL ÉTUDIANT PRIVÉ (11 pièces) ----
    (
        "prive",
        "1 copie légalisée du passeport (face + page de la date d'entrée)",
        "Photocopie de la page d'identité et de la page comportant le cachet d'entrée au Maroc, légalisée à la Moqataa (arrondissement).",
        "Indispensable avec le cachet de la première entrée au Maroc.",
        "Inclure également la copie de l'ancienne carte de séjour (recto/verso).",
        0,
        0,
        1,
    ),
    (
        "prive",
        "Attestation de scolarité originale",
        "Délivrée par votre établissement privé pour l'année universitaire en cours.",
        "",
        "",
        0,
        0,
        2,
    ),
    (
        "prive",
        "Attestation d'inscription homologuée originale",
        "À faire homologuer au guichet réservé aux établissements d'enseignement supérieur privé (Lundi & Mercredi 09h30–12h30, Vendredi 09h30–12h00).",
        "À préparer en avance pour éviter les files d'attente au guichet.",
        "Doit être renouvelée pour l'année académique en cours.",
        0,
        0,
        3,
    ),
    (
        "prive",
        "1 copie légalisée d'attestation de bourse, couverture de l'Ambassade ou virements bancaires",
        "Justificatif de ressources financières suffisant pour couvrir le séjour étudiant au Maroc.",
        "",
        "",
        0,
        0,
        4,
    ),
    (
        "prive",
        "Contrat de bail (original + 1 copie légalisée)",
        "Contrat de location à votre nom, légalisé par le propriétaire et le locataire à la Moqataa.",
        "",
        "",
        0,
        0,
        5,
    ),
    (
        "prive",
        "1 copie de la quittance d'électricité REDAL du dernier mois",
        "Facture récente correspondant à l'adresse figurant sur le contrat de bail.",
        "",
        "",
        0,
        0,
        6,
    ),
    (
        "prive",
        "Quittance de loyer",
        "Reçu de paiement du loyer récent délivré par le propriétaire.",
        "",
        "",
        0,
        0,
        7,
    ),
    (
        "prive",
        "Certificat médical (mentionnant « aucune maladie contagieuse »)",
        "Délivré par un médecin généraliste au Maroc précisant explicitement l'absence de maladie contagieuse.",
        "",
        "",
        0,
        0,
        8,
    ),
    (
        "prive",
        "Casier judiciaire",
        "Extrait de casier judiciaire récent (moins de 3 mois).",
        "Casier judiciaire du pays d'origine (Niger) pour la première demande.",
        "Fiche anthropométrique / casier judiciaire délivré au Maroc (Tribunal ou DGSN).",
        0,
        0,
        9,
    ),
    (
        "prive",
        "7 photos d'identité (3,5 × 4,5 cm, fond gris clair)",
        "Format biométrique récent, visage dégagé, fond gris clair impératif.",
        "",
        "",
        0,
        0,
        10,
    ),
    (
        "prive",
        "Frais de timbre fiscal",
        "Timbre fiscal à acheter ou régler lors du dépôt du dossier à la préfecture de police.",
        "100 DH — Première demande (carte valable 1 an)",
        "300 DH — Renouvellement (carte valable 3 ans)",
        1,
        0,
        11,
    ),
    # ---- PROFIL ÉTUDIANT PUBLIC / BOURSIER (10 pièces) ----
    (
        "public",
        "1 copie légalisée du passeport (face + page de la date d'entrée)",
        "Photocopie de la page d'identité et du cachet d'entrée au Maroc, légalisée à la Moqataa.",
        "Indispensable avec le cachet de la première entrée au Maroc.",
        "Joindre la copie recto/verso de l'ancienne carte de séjour.",
        0,
        0,
        1,
    ),
    (
        "public",
        "Attestation d'inscription",
        "Attestation d'inscription originale délivrée par votre faculté, école publique ou institut (AMCI).",
        "",
        "",
        0,
        0,
        2,
    ),
    (
        "public",
        "Attestation de bourse",
        "Attestation de bourse AMCI ou de l'État nigérien pour l'année en cours.",
        "",
        "",
        0,
        0,
        3,
    ),
    (
        "public",
        "Contrat de bail légalisé OU attestation d'hébergement à la cité universitaire",
        "L'attestation d'hébergement en cité universitaire remplace le bail, la facture REDAL et la quittance de loyer.",
        "",
        "",
        0,
        0,
        4,
    ),
    (
        "public",
        "Facture d'électricité REDAL (si hors cité)",
        "Non requise si vous fournissez une attestation d'hébergement en cité universitaire.",
        "",
        "",
        0,
        1,
        5,
    ),
    (
        "public",
        "Quittance de paiement de loyer (si hors cité)",
        "Non requise si vous fournissez une attestation d'hébergement en cité universitaire.",
        "",
        "",
        0,
        1,
        6,
    ),
    (
        "public",
        "Certificat médical",
        "Certificat médical récent attestant l'absence de maladie contagieuse.",
        "",
        "",
        0,
        0,
        7,
    ),
    (
        "public",
        "Casier judiciaire",
        "Extrait de casier judiciaire récent (moins de 3 mois).",
        "Casier judiciaire du pays d'origine (Niger) pour la première demande.",
        "Casier judiciaire / fiche anthropométrique délivrée au Maroc.",
        0,
        0,
        8,
    ),
    (
        "public",
        "7 photos d'identité (3,5 × 4,5 cm, fond gris clair)",
        "Format biométrique récent, visage dégagé, fond gris clair impératif.",
        "",
        "",
        0,
        0,
        9,
    ),
    (
        "public",
        "Frais de timbre fiscal",
        "Timbre fiscal à régler lors du dépôt du dossier à la préfecture de police.",
        "100 DH — Première demande (carte valable 1 an)",
        "300 DH — Renouvellement (carte valable 3 ans)",
        1,
        0,
        10,
    ),
]


def _existing_upload(subdir: str, filename: str) -> str:
    """Retourne l'URL /static/uploads/... si le média optimisé existe déjà sur disque."""
    return f"/static/uploads/{subdir}/{filename}" if (UPLOADS_DIR / subdir / filename).is_file() else ""


def seed_all() -> None:
    """Initialise la base SQLite et insère les données de démarrage sans doublons."""
    init_db()
    ensure_upload_dirs()
    today = date.today()

    with db_session() as conn:
        # 1. Settings (INSERT OR IGNORE pour préserver les modifications admin)
        for key, value, label, category in DEFAULT_SETTINGS:
            conn.execute(
                """
                INSERT OR IGNORE INTO settings (key, value, label, category)
                VALUES (?, ?, ?, ?)
                """,
                (key, value, label, category),
            )

        # 2. Checklist Carte de Séjour
        if conn.execute("SELECT COUNT(*) FROM checklist_items").fetchone()[0] == 0:
            conn.executemany(
                """
                INSERT INTO checklist_items
                    (profile, title, details, first_request_note, renewal_note,
                     is_fee, replaceable_by_cite, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                DEFAULT_CHECKLIST,
            )

        # 3. Mandats & Membres du Bureau (2026-2027 actif + archives 2025-2026 & 2024-2025)
        if conn.execute("SELECT COUNT(*) FROM mandates").fetchone()[0] == 0:
            poster_2627 = _existing_upload("bureau", "mandat-2026-2027.webp")
            poster_2526 = _existing_upload("bureau", "mandat-2025-2026.webp")
            poster_2425 = _existing_upload("bureau", "mandat-2024-2025.webp")

            # Mandat actif : Bureau Exécutif Régional 2026-2027
            cur_2627 = conn.execute(
                """
                INSERT INTO mandates (label, slogan, poster_path, is_active, sort_order)
                VALUES (?, ?, ?, 1, 1)
                """,
                (
                    "2026-2027",
                    "Bureau Exécutif — Sous-section Rabat",
                    poster_2627,
                ),
            )
            m_2627_id = int(cur_2627.lastrowid)

            members_2627 = [
                ("Alassane Adamou Yassir", "Secrétaire Général", "Coordination générale de la sous-section.", "+22774010138", "2627-1-alassane-adamou-yassir.webp"),
                ("Abdou Seybou Ibrahim", "Secrétaire Général Adjoint", "Appui et suivi des dossiers.", "+22780769077", "2627-2-abdou-seybou-ibrahim.webp"),
                ("Sani Garba Farid", "Chargé Académique Scientifique", "Études, orientation et tutorat.", "+212785214376", "2627-3-sani-garba-farid.webp"),
                ("Salissou Malam Abdou Mahamadou", "Chargé Culturel et Social", "Culture, sorties et entraide.", "", "2627-4-salissou-malam-abdou-mahamadou.webp"),
                ("Moumouni Illiassou Oumarou Farouck", "Chargé Mobilisation et Intégration", "Accueil des nouveaux arrivants.", "", "2627-5-moumouni-illiassou-oumarou-farouck.webp"),
                ("Mouhamadou Mamane Reinatou", "Trésorière Générale", "Cotisations et budget.", "+212620543210", "2627-6-mouhamadou-mamane-reinatou.webp"),
                ("Abdoul Moumouni Hamidou", "Chargé Communication", "Annonces et réseaux sociaux.", "+22789699914", "2627-7-abdoul-moumouni-hamidou.webp"),
                ("Issa Boubacar Ramadan", "Chargé Sportif", "Sport et tournois étudiants.", "+212614856377", "2627-8-issa-boubacar-ramadan.webp"),
                ("Mohammed Alhassane Madalia", "Présidente Commission Féminine", "Actions et entraide féminine.", "", "2627-9-mohammed-alhassane-madalia.webp"),
                ("Ibrahima Issoufou Mazida", "Vice-Présidente Commission Féminine", "Appui à la commission féminine.", "", "2627-10-ibrahima-issoufou-mazida.webp"),
                ("Salé Moussa Mahamadou Fayçal", "Commissaire aux comptes", "Suivi des comptes.", "", "2627-11-sale-moussa-mahamadou-faycal.webp"),
            ]
            for idx, (name, role, bio, wa, photo_file) in enumerate(members_2627, start=1):
                photo_url = _existing_upload("bureau", photo_file)
                conn.execute(
                    """
                    INSERT INTO bureau_members
                        (mandate_id, full_name, role, bio, whatsapp, photo_path, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (m_2627_id, name, role, bio, wa, photo_url, idx),
                )

            # Archive Mandat 2025-2026
            cur = conn.execute(
                """
                INSERT INTO mandates (label, slogan, poster_path, is_active, sort_order)
                VALUES (?, ?, ?, 0, 2)
                """,
                (
                    "2025-2026",
                    "Ensemble, faisons de l'ANEM Rabat une priorité — Une équipe, une vision, un changement !",
                    poster_2526,
                ),
            )
            m_2526_id = int(cur.lastrowid)

            members_2526 = [
                ("Kallamou Mamane Fanata", "Secrétaire Générale", "", "", "2526-1-kallamou-mamane-fanata.webp"),
                ("Mohamed Maman Kouroukoutou", "Secrétaire Général Adjoint", "", "", "2526-2-mohamed-maman-kouroukoutou.webp"),
                ("Alassane Adamou Yassir", "Chargé Académique", "", "", "2526-3-alassane-adamou-yassir.webp"),
                ("Fanta Abba Issoufou", "Trésorière Générale", "", "", "2526-4-fanta-abba-issoufou.webp"),
                ("Samira Mamane", "Chargée Culturelle", "", "", "2526-5-samira-mamane.webp"),
                ("M. Salé Fayçal", "Chargé à la Communication", "", "", "2526-6-m-sale-faycal.webp"),
                ("Soumana Hassane Moudassir", "Chargé Sportif", "", "", "2526-7-soumana-hassane-moudassir.webp"),
                ("Harouna Garba Boubacar", "Chargé à la Mobilisation", "", "", "2526-8-harouna-garba-boubacar.webp"),
                ("Amira Ibrahim M. Daré", "Chargée à la Commission Féminine", "", "", "2526-9-amira-ibrahim-m-dare.webp"),
            ]
            for idx, (name, role, bio, wa, photo_file) in enumerate(members_2526, start=1):
                photo_url = _existing_upload("bureau", photo_file)
                conn.execute(
                    """
                    INSERT INTO bureau_members
                        (mandate_id, full_name, role, bio, whatsapp, photo_path, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (m_2526_id, name, role, bio, wa, photo_url, idx),
                )

            # Archive Mandat 2024-2025
            cur2 = conn.execute(
                """
                INSERT INTO mandates (label, slogan, poster_path, is_active, sort_order)
                VALUES (?, ?, ?, 0, 3)
                """,
                (
                    "2024-2025",
                    "L'équipe de la relève pour le meilleur changement",
                    poster_2425,
                ),
            )
            m_2425_id = int(cur2.lastrowid)
            members_2425 = [
                ("Abdoul Amine", "Secrétaire Général"),
                ("Moctar", "Secrétaire Général Adjoint"),
                ("Fatima", "Chargée Culturelle"),
                ("Najaatou", "Trésorière Générale"),
                ("Fatouma", "Chargée à la Mobilisation"),
                ("Youssouf", "Chargé Sportif"),
                ("Nana Aichatou", "Chargée à la Communication"),
                ("Ridouane H. Yaye", "Chargé Académique"),
            ]
            for idx, (name, role) in enumerate(members_2425, start=1):
                conn.execute(
                    """
                    INSERT INTO bureau_members
                        (mandate_id, full_name, role, bio, whatsapp, photo_path, sort_order)
                    VALUES (?, ?, ?, '', '', '', ?)
                    """,
                    (m_2425_id, name, role, idx),
                )

        # 4. Événements (À venir calculés dynamiquement + Archives réelles 2025)
        if conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0:
            ev_img_conf = _existing_upload("gallery", "conference-academique.webp")
            ev_img_integ = _existing_upload("gallery", "integration-2025.webp")
            ev_img_aes = _existing_upload("gallery", "journee-integration-aes.webp")
            ev_img_rupture = _existing_upload("gallery", "rupture-collective-ramadan.webp")
            ev_img_plage = _existing_upload("gallery", "sortie-plage-rabat.webp")

            seed_events = [
                # À venir (toujours futurs au lancement initial)
                (
                    "Atelier Carte de Séjour & Démarches Administratives",
                    (today + timedelta(days=12)).isoformat(),
                    "10:00",
                    "13:00",
                    "Faculté des Sciences de Rabat (Avenue Ibn Battouta)",
                    "https://www.google.com/maps/search/?api=1&query=Faculte+des+Sciences+Rabat",
                    "Séance pratique d'accompagnement pour préparer vos dossiers de première demande et de renouvellement de carte de séjour (public et privé), homologation et légalisation.",
                    ev_img_conf,
                ),
                (
                    "Fada Culturelle & Soirée d'Accueil des Nouveaux",
                    (today + timedelta(days=28)).isoformat(),
                    "16:00",
                    "20:00",
                    "Cité Universitaire Internationale, Rabat",
                    "https://www.google.com/maps/search/?api=1&query=Cite+Universitaire+Internationale+Rabat",
                    "Moment convivial autour du thé pour accueillir les nouveaux arrivants, partager les bons plans sur Rabat et tisser des liens durables entre promotions.",
                    ev_img_integ,
                ),
                # Archives réelles 2025
                (
                    "Sortie à la plage — Cohésion étudiante",
                    "2025-05-31",
                    "09:00",
                    "18:00",
                    "Point de rassemblement : Sup MTI Rabat (direction Plage des Nations)",
                    "https://www.google.com/maps/search/?api=1&query=Sup+MTI+Rabat",
                    "Journée de détente, jeux collectifs et échanges au bord de la mer entre les étudiants nigériens de Rabat.",
                    ev_img_plage,
                ),
                (
                    "Rupture collective du jeûne — Ramadan AES",
                    "2025-03-22",
                    "18:00",
                    "21:00",
                    "Salle de conférence, Faculté des Sciences de Rabat",
                    "https://www.google.com/maps/search/?api=1&query=Faculte+des+Sciences+Rabat",
                    "Ftour communautaire et moment de fraternité organisé à l'occasion du mois béni de Ramadan.",
                    ev_img_rupture,
                ),
                (
                    "Journée d'Intégration Nigérienne — AES",
                    "2025-01-11",
                    "09:30",
                    "18:00",
                    "Faculté des Sciences de Rabat",
                    "https://www.google.com/maps/search/?api=1&query=Faculte+des+Sciences+Rabat",
                    "Célébration de la culture nigérienne, conférences d'orientation académique et accueil des nouveaux étudiants de la promotion 2024-2025.",
                    ev_img_aes,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO events
                    (title, event_date, start_time, end_time, location, maps_url, description, image_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_events,
            )

        # 5. Annonces Logement & Colocation (3 validées récentes + 1 en attente + 1 expirée > 30j)
        if conn.execute("SELECT COUNT(*) FROM housing_listings").fetchone()[0] == 0:
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            old_str = (datetime.now(timezone.utc) - timedelta(days=42)).strftime("%Y-%m-%d %H:%M:%S")
            seed_housing = [
                (
                    "Chambre en colocation calme proche Tramway",
                    "Agdal",
                    1350,
                    "Colocation",
                    "Appartement lumineux à 5 min à pied de l'arrêt de tram Agdal et proche de la FSR. Cuisine équipée, Wi-Fi fibre partagé, contrat de bail possible pour la carte de séjour.",
                    "Ibrahim M.",
                    "212770010264",
                    "approved",
                    now_str,
                    now_str,
                ),
                (
                    "Place en colocation étudiante (filles uniquement)",
                    "Hassan",
                    1100,
                    "Colocation",
                    "Colocation sérieuse dans un appartement sécurisé proche du centre-ville et du tramway. Eau et électricité partagés équitablement.",
                    "Aïchatou S.",
                    "212619226207",
                    "approved",
                    now_str,
                    now_str,
                ),
                (
                    "Studio meublé proche Faculté des Sciences & Madinat Al Irfane",
                    "Al Irfane",
                    2200,
                    "Studio",
                    "Studio propre et calme, idéal pour étudiant(e) en Master ou cycle d'ingénieur à Al Irfane / ENSIAS / EMI. Contrat de bail légalisé inclus.",
                    "Ousmane H.",
                    "212770010264",
                    "approved",
                    now_str,
                    now_str,
                ),
                (
                    "Chambre individuelle disponible dès le 1er du mois",
                    "Salé Tabriquet",
                    950,
                    "Chambre",
                    "À 7 minutes du tramway vers Rabat. Quartier calme avec commerces à proximité. Idéal petit budget étudiant.",
                    "Moussa K.",
                    "212770010264",
                    "pending",
                    now_str,
                    None,
                ),
                (
                    "Ancienne annonce expirée (test archivage 30j)",
                    "Océan",
                    1200,
                    "Colocation",
                    "Cette annonce a plus de 30 jours et est automatiquement masquée côté public.",
                    "Test Archive",
                    "212770010264",
                    "approved",
                    old_str,
                    old_str,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO housing_listings
                    (title, district, price_dh, housing_type, description, contact_name, whatsapp, status, created_at, approved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_housing,
            )

        # Photos d'exemple pour les logements de démonstration (uniquement si l'annonce existe sans média)
        demo_housing_photos = [
            ("Chambre en colocation calme proche Tramway", "demo-coloc-agdal.webp"),
            ("Place en colocation étudiante (filles uniquement)", "demo-coloc-hassan.webp"),
            ("Studio meublé proche Faculté des Sciences & Madinat Al Irfane", "demo-studio-irfane.webp"),
        ]
        for h_title, fname in demo_housing_photos:
            photo_url = _existing_upload("housing", fname)
            if not photo_url:
                continue
            row_h = conn.execute(
                "SELECT id FROM housing_listings WHERE title = ? ORDER BY id ASC LIMIT 1",
                (h_title,),
            ).fetchone()
            if not row_h:
                continue
            has_media = conn.execute(
                "SELECT 1 FROM housing_media WHERE listing_id = ? LIMIT 1",
                (row_h["id"],),
            ).fetchone()
            if not has_media:
                conn.execute(
                    """
                    INSERT INTO housing_media (listing_id, media_type, file_path, width, height)
                    VALUES (?, 'image', ?, 1200, 675)
                    """,
                    (row_h["id"], photo_url),
                )

        # 6. Galerie classée par année (2025 & 2024)
        if conn.execute("SELECT COUNT(*) FROM gallery_albums").fetchone()[0] == 0:
            cur_2025 = conn.execute(
                "INSERT INTO gallery_albums (title, year, description) VALUES (?, ?, ?)",
                (
                    "Vie associative & Activités 2025",
                    2025,
                    "Journée d'intégration, conférence, fada culturelle, rupture collective de Ramadan et sortie plage.",
                ),
            )
            alb_2025 = int(cur_2025.lastrowid)

            media_2025 = [
                ("gallery", "integration-2025.webp", "", "image", "Journée d'Intégration 2025 — Accueil des nouveaux étudiants"),
                ("gallery", "conference-academique.webp", "", "image", "Conférence d'orientation académique à Rabat"),
                ("gallery", "journee-integration-aes.webp", "", "image", "Célébration culturelle AES — Rabat"),
                ("gallery", "rupture-collective-ramadan.webp", "", "image", "Rupture collective du jeûne — Ramadan 2025"),
                ("gallery", "sortie-plage-rabat.webp", "", "image", "Sortie détente à la plage — Mai 2025"),
                ("gallery", "assemblee-generale-amphi.webp", "", "image", "Assemblée & conférence en amphithéâtre"),
                ("videos", "fada.mp4", "fada.poster.webp", "video", "Fada culturelle ANEM Rabat"),
                ("videos", "aes.mp4", "aes.poster.webp", "video", "Temps forts — Journée AES Rabat"),
                ("videos", "atelier.mp4", "atelier.poster.webp", "video", "Atelier & échanges entre étudiants"),
                ("videos", "gateau.mp4", "gateau.poster.webp", "video", "Moment de convivialité communautaire"),
            ]
            for subdir, fname, poster_name, mtype, caption in media_2025:
                url = _existing_upload(subdir, fname)
                if url:
                    poster_url = _existing_upload(subdir, poster_name) if poster_name else ""
                    conn.execute(
                        """
                        INSERT INTO gallery_media (album_id, media_type, file_path, poster_path, caption, width, height)
                        VALUES (?, ?, ?, ?, ?, 1280, 720)
                        """,
                        (alb_2025, mtype, url, poster_url, caption),
                    )

            cur_2024 = conn.execute(
                "INSERT INTO gallery_albums (title, year, description) VALUES (?, ?, ?)",
                (
                    "Rétrospective 2024",
                    2024,
                    "Participation au concours inter-villes du 18 décembre et souvenirs du mandat 2024-2025.",
                ),
            )
            alb_2024 = int(cur_2024.lastrowid)
            url_2024 = _existing_upload("gallery", "concours-18-decembre.webp")
            if url_2024:
                conn.execute(
                    """
                    INSERT INTO gallery_media (album_id, media_type, file_path, caption, width, height)
                    VALUES (?, 'image', ?, ?, 1280, 720)
                    """,
                    (alb_2024, url_2024, "Remise d'attestation — Concours inter-villes du 18 décembre 2024"),
                )

        # 7. Les membres recensés démarrent à zéro (remplis via /recensement, les événements ou /admin/members)

        # 8. Exemple dans la Boîte à idées
        if conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 0:
            conn.execute(
                """
                INSERT INTO feedback (category, message, author_name, contact)
                VALUES ('idee', ?, 'Un étudiant de L2', '')
                """,
                ("Organiser une séance de révision collective avant les examens de fin de semestre à la FSR.",),
            )

        # 9. Exemples initiaux pour /colis (uniquement si table vide)
        if conn.execute("SELECT COUNT(*) FROM travel_ads").fetchone()[0] == 0:
            demo_colis = [
                (
                    "colis_accepte",
                    "Vol Casablanca → Niamey : petits colis et courriers",
                    "Rabat / Casablanca",
                    "Niamey",
                    (today + timedelta(days=14)).isoformat(),
                    "Jusqu'à 5 kg (documents, vêtements)",
                    "À discuter",
                    "Je rentre à Niamey en vol direct RAM. Remise en main propre à Rabat-Agdal avant le départ, contrôle du contenu ensemble.",
                    "Harouna S.",
                    "212611000011",
                    "approved",
                ),
                (
                    "kilos_vente",
                    "10 kg disponibles sur trajet Niamey → Rabat",
                    "Niamey",
                    "Rabat",
                    (today + timedelta(days=22)).isoformat(),
                    "10 kg disponibles",
                    "80 DH / kg",
                    "Bagage enregistré avec 10 kg libres au retour vers le Maroc. Idéal pour épices emballées, tenues traditionnelles ou documents.",
                    "Mariama K.",
                    "212611000012",
                    "approved",
                ),
                (
                    "valise_vente",
                    "Valise rigide 23 kg quasi neuve à céder",
                    "Rabat",
                    "Niamey",
                    (today + timedelta(days=30)).isoformat(),
                    "Grande taille 23 kg (4 roues)",
                    "350 DH",
                    "Valise utilisée une seule fois, fermeture à code fonctionnelle. Disponible à Al Irfane près du tramway.",
                    "Issoufou B.",
                    "212611000013",
                    "approved",
                ),
            ]
            conn.executemany(
                """
                INSERT INTO travel_ads (
                    ad_type, title, departure_city, arrival_city, travel_date,
                    capacity_or_weight, price_text, description, contact_name, whatsapp, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                demo_colis,
            )

        # 10. Exemples initiaux pour /services (uniquement si table vide)
        if conn.execute("SELECT COUNT(*) FROM community_services").fetchone()[0] == 0:
            demo_services = [
                (
                    "Saveurs du Niger à Rabat",
                    "Plats nigériens",
                    "Agdal",
                    "Dès 35 DH / plat",
                    "Dambou, riz gras, massa, jus de bissap et gingembre faits maison sur commande le week-end. Livraison possible à Agdal et Al Irfane.",
                    _existing_upload("services", "demo-plats-nigeriens.webp"),
                    "212611000021",
                    "approved",
                ),
                (
                    "Tresses & Coiffure Afro Étudiante",
                    "Coiffure",
                    "Al Irfane",
                    "À partir de 100 DH",
                    "Tresses collées, box braids, vanilles et entretien cheveux naturels sur rendez-vous près de la Cité Internationale.",
                    _existing_upload("services", "demo-coiffure-afro.webp"),
                    "212611000022",
                    "approved",
                ),
                (
                    "Dépannage PC & Installation Logiciels",
                    "Réparation PC / Téléphone",
                    "Hassan",
                    "À partir de 80 DH",
                    "Installation Windows/Linux, nettoyage PC lent, récupération de fichiers, pack Office et outils d'ingénierie pour étudiants.",
                    _existing_upload("services", "demo-depannage-pc.webp"),
                    "212611000023",
                    "approved",
                ),
            ]
            conn.executemany(
                """
                INSERT INTO community_services (
                    business_name, category, district, price_hint, description, image_path, whatsapp, status, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '+60 days'))
                """,
                demo_services,
            )

        # Complète les photos des services de démonstration si existants sans image
        demo_service_photos = [
            ("Saveurs du Niger à Rabat", "demo-plats-nigeriens.webp"),
            ("Tresses & Coiffure Afro Étudiante", "demo-coiffure-afro.webp"),
            ("Dépannage PC & Installation Logiciels", "demo-depannage-pc.webp"),
        ]
        for s_name, fname in demo_service_photos:
            photo_url = _existing_upload("services", fname)
            if photo_url:
                conn.execute(
                    """
                    UPDATE community_services
                    SET image_path = ?
                    WHERE business_name = ? AND COALESCE(TRIM(image_path), '') = ''
                    """,
                    (photo_url, s_name),
                )


if __name__ == "__main__":
    seed_all()
    print("Base SQLite initialisée (mode WAL) avec succès.")
