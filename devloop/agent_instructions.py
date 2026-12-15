"""Shared, non-executable instructions included in DevLoop agent prompts."""
from __future__ import annotations


UTF8_FILE_HANDLING_INSTRUCTIONS = """## Lecture et préservation UTF-8

Lis explicitement les fichiers texte en UTF-8. Sous Windows PowerShell, utilise
`Get-Content -Encoding UTF8` (avec `-Raw` si nécessaire). Une apparence de
caractères corrompus dans un terminal ne constitue pas une corruption du fichier :
avant toute conclusion, vérifie une lecture UTF-8 explicite et, si le doute
persiste, les octets ou points de code. Préserve l'encodage UTF-8 lors des
modifications. Ne corrige jamais des caractères sur la seule base d'un affichage
terminal potentiellement mal décodé."""
