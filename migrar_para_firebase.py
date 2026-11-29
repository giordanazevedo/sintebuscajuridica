r"""
Script de migração Railway PostgreSQL / Backup JSON -> Firebase Cloud Firestore.

Modos de uso:
1) Subir a partir do backup JSON já exportado do Railway (mais rápido):
   .\.venv\Scripts\python.exe migrar_para_firebase.py --credentials firebase-credentials.json

   (Por padrão lê 'backup_migracao_railway_atual.json' se existir.)

2) Subir direto do Railway PostgreSQL para o Firebase Firestore:
   .\.venv\Scripts\python.exe migrar_para_firebase.py --source-postgres "postgresql://..." --credentials firebase-credentials.json

3) Apenas verificar se todos os registros do JSON/Railway estão no Firestore:
   .\.venv\Scripts\python.exe migrar_para_firebase.py --credentials firebase-credentials.json --verify-only
"""
import argparse
import json
import os
import sys
from datetime import datetime


def carregar_de_postgres(postgres_url: str):
    try:
        import psycopg2
    except ImportError:
        print("❌ Biblioteca 'psycopg2' não instalada. Instale com: pip install psycopg2-binary")
        sys.exit(1)

    url = postgres_url.strip().strip('"').strip("'")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    if "sslmode=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}sslmode=require"

    print("🔌 Conectando ao PostgreSQL do Railway...")
    conn = psycopg2.connect(dsn=url, connect_timeout=15)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT dados FROM casos_herdeiros
                ORDER BY (dados->>'ultima_atualizacao') DESC NULLS LAST
            """)
            dados = [row[0] for row in cur.fetchall() if isinstance(row[0], dict)]
    finally:
        conn.close()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"backup_migracao_railway_{ts}.json"
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2, default=str)
    print(f"📥 Lidos {len(dados)} registros do Railway (backup salvo em {backup_path}).")
    return dados


def carregar_de_json(json_path: str):
    if not os.path.exists(json_path):
        print(f"❌ Arquivo JSON não encontrado: {json_path}")
        sys.exit(1)
    with open(json_path, "r", encoding="utf-8") as f:
        dados = json.load(f)
    if not isinstance(dados, list):
        print("❌ O arquivo JSON precisa conter uma lista de registros.")
        sys.exit(1)
    print(f"📂 Lidos {len(dados)} registros de {json_path}.")
    return dados


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Migra os casos de herdeiros para o Firebase Cloud Firestore."
    )
    parser.add_argument(
        "--from-json",
        default="backup_migracao_railway_atual.json",
        help="Arquivo JSON com os dados a importar (padrão: backup_migracao_railway_atual.json).",
    )
    parser.add_argument(
        "--source-postgres",
        default="",
        help="Opcional: lê diretamente do PostgreSQL do Railway em vez do JSON local.",
    )
    parser.add_argument(
        "--credentials",
        default="",
        help="Caminho para o arquivo JSON da chave de serviço do Firebase (ex: firebase-credentials.json).",
    )
    parser.add_argument(
        "--project-id",
        default="",
        help="Opcional: ID do projeto Firebase (se usar ADC em vez de arquivo de chave).",
    )
    parser.add_argument(
        "--collection",
        default="",
        help="Opcional: nome da coleção no Firestore (padrão: casos_herdeiros).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Apenas verifica se todos os IDs de origem já existem no Firestore.",
    )
    args = parser.parse_args()

    # Configura variáveis de ambiente antes de importar database.py
    if args.credentials:
        if not os.path.exists(args.credentials):
            print(f"❌ Arquivo de credenciais não encontrado: {args.credentials}")
            sys.exit(1)
        os.environ["FIREBASE_CREDENTIALS_PATH"] = os.path.abspath(args.credentials)
    if args.project_id:
        os.environ["FIREBASE_PROJECT_ID"] = args.project_id
    if args.collection:
        os.environ["FIRESTORE_COLLECTION"] = args.collection

    import database as db

    if not db.usar_firestore():
        print("❌ Credenciais do Firebase não encontradas.")
        print("   Informe --credentials caminho/para/firebase-credentials.json")
        print("   ou coloque o arquivo como 'firebase-credentials.json' na raiz do projeto.")
        sys.exit(1)

    if args.source_postgres:
        dados = carregar_de_postgres(args.source_postgres)
    else:
        dados = carregar_de_json(args.from_json)

    ids_origem = {str(c.get("id") or "").strip() for c in dados if isinstance(c, dict) and c.get("id")}
    if not ids_origem:
        print("❌ Nenhum registro com ID válido encontrado para migrar.")
        sys.exit(1)

    print(f"🔥 Conectando ao Firebase Firestore (coleção '{db.COLLECTION_NAME}')...")
    db.get_client()

    if not args.verify_only:
        total = db.migrar_de_json(dados)
        print(f"📤 {total} documentos enviados em lote para o Firestore.")

    # Verificação independente lendo direto do Firestore (sem cache)
    db.invalidar_cache()
    docs_firestore = db.carregar_todos()
    ids_destino = {str(c.get("id") or "").strip() for c in docs_firestore if isinstance(c, dict) and c.get("id")}

    faltando = ids_origem - ids_destino
    extras = ids_destino - ids_origem
    print(f"📊 Origem:    {len(ids_origem)} registros")
    print(f"📊 Firestore: {len(ids_destino)} registros")

    if faltando:
        print(f"⚠️ {len(faltando)} registros ausentes no Firestore: {sorted(list(faltando))[:10]}")
        sys.exit(2)
    if extras:
        print(f"ℹ️ {len(extras)} registros extras já existentes no Firestore.")

    print("🎉 Migração para Firebase Cloud Firestore 100% validada!")


if __name__ == "__main__":
    main()
