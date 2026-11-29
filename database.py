"""
Módulo de persistência Firebase Cloud Firestore para gestão de herdeiros do SINTE-PI.

Como ativar o Firestore (em ordem de prioridade):
1. Variável de ambiente FIREBASE_CREDENTIALS (ou FIREBASE_SERVICE_ACCOUNT) com o JSON da chave de serviço
2. Variável FIREBASE_CREDENTIALS_PATH ou GOOGLE_APPLICATION_CREDENTIALS apontando para o arquivo .json
3. Arquivo local 'firebase-credentials.json' (ou 'firebase_credentials.json') na raiz do projeto
4. Credenciais nativas do ambiente Google Cloud / Firebase (ADC), quando FIREBASE_PROJECT_ID,
   USE_FIRESTORE=true ou ambiente gerenciado (K_SERVICE / FUNCTION_TARGET) estiver definido

Otimizações para o plano gratuito do Firestore (50k leituras/dia, 20k escritas/dia):
- Cache em memória thread-safe (TTL configurável via FIRESTORE_CACHE_TTL, padrão 300s)
  invalidado/atualizado imediatamente em toda operação de escrita.
- Escrita incremental (diff) em salvar_todos(): grava apenas documentos realmente
  criados ou alterados e remove apenas os deletados, usando WriteBatch (até 450 ops/lote).

Se o Firestore não estiver configurado, o server.py usa o fallback JSON local.
"""
import base64
import copy
import glob
import json
import os
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COLLECTION_NAME = os.environ.get("FIRESTORE_COLLECTION", "casos_herdeiros").strip() or "casos_herdeiros"
FIRESTORE_DATABASE = os.environ.get("FIRESTORE_DATABASE", "(default)").strip() or "(default)"
CACHE_TTL_SECONDS = int(os.environ.get("FIRESTORE_CACHE_TTL", "300"))
BATCH_LIMIT = 450

_db_client = None
_db_lock = threading.Lock()

# Cache em memória para economizar leituras no plano gratuito e calcular diff em salvar_todos()
_cache_lock = threading.RLock()
_cache_by_id = {}       # id -> dict do caso
_cache_serial = {}      # id -> json string canônica para diff exato
_cache_loaded = False
_cache_timestamp = 0.0


def _encontrar_arquivo_credenciais():
    """Localiza o arquivo de chave de serviço do Firebase, se existir."""
    for env_key in ("FIREBASE_CREDENTIALS_PATH", "GOOGLE_APPLICATION_CREDENTIALS"):
        caminho = os.environ.get(env_key, "").strip()
        if caminho and os.path.exists(caminho):
            return caminho

    for nome in ("firebase-credentials.json", "firebase_credentials.json"):
        caminho = os.path.join(BASE_DIR, nome)
        if os.path.exists(caminho):
            return caminho

    # Também detecta o padrão padrão baixado do Console do Firebase (*firebase-adminsdk*.json)
    padroes = sorted(glob.glob(os.path.join(BASE_DIR, "*firebase-adminsdk*.json")))
    if padroes:
        return padroes[0]

    return ""


def _carregar_credenciais_env():
    """Retorna dict de credenciais JSON (ou Base64 do JSON) se definido em variável de ambiente."""
    for env_key in ("FIREBASE_CREDENTIALS", "FIREBASE_SERVICE_ACCOUNT"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        # Remove aspas externas acidentais (ex: coladas em painéis de variáveis)
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1].strip()
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("type") == "service_account":
                return data
        except Exception:
            # Tenta decodificar caso tenha sido salvo em Base64
            try:
                decoded = base64.b64decode(raw).decode("utf-8")
                data = json.loads(decoded)
                if isinstance(data, dict) and data.get("type") == "service_account":
                    return data
            except Exception as e:
                print(f"⚠️ Variável {env_key} não contém um JSON/Base64 válido de conta de serviço: {e}")
    return None


def _is_ambiente_gcp_nativo():
    """Detecta execução nativa em Firebase / Cloud Run / Cloud Functions / App Hosting."""
    if os.environ.get("USE_FIRESTORE", "").strip().lower() in ("1", "true", "yes", "sim"):
        return True
    if os.environ.get("FIREBASE_PROJECT_ID", "").strip():
        return True
    if os.environ.get("K_SERVICE") or os.environ.get("FUNCTION_TARGET") or os.environ.get("FIREBASE_CONFIG"):
        return True
    return False


def usar_firestore():
    """Retorna True se o Firebase Cloud Firestore está configurado."""
    if os.environ.get("DISABLE_FIRESTORE", "").strip().lower() in ("1", "true", "yes"):
        return False
    return bool(
        _carregar_credenciais_env()
        or _encontrar_arquivo_credenciais()
        or _is_ambiente_gcp_nativo()
    )


def usar_banco():
    """Retorna True se há um banco em nuvem configurado (Firebase Firestore)."""
    return usar_firestore()


# Alias de compatibilidade com código legado que chamava db.usar_postgres()
usar_postgres = usar_banco


def nome_banco():
    """Retorna o nome amigável do backend de persistência ativo."""
    return "Firebase Firestore" if usar_firestore() else "JSON local"


def _serializar_canonico(obj) -> str:
    """Serialização determinística para detectar exatamente quais registros mudaram."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _limpar_para_firestore(obj):
    """Garante tipos 100% serializáveis pelo Firestore (dict/list/str/int/float/bool/None)."""
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


def _ordenar_casos(lista_casos):
    """Mantém a mesma ordenação do PostgreSQL: ultima_atualizacao DESC NULLS LAST."""
    def _chave(item):
        val = item.get("ultima_atualizacao") if isinstance(item, dict) else None
        if not val:
            return (0, "")
        return (1, str(val))

    return sorted(lista_casos, key=_chave, reverse=True)


def get_client():
    """Inicializa (uma única vez) e retorna o cliente do Cloud Firestore."""
    global _db_client
    if _db_client is not None:
        return _db_client

    with _db_lock:
        if _db_client is not None:
            return _db_client

        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except ImportError:
            print("❌ firebase-admin não instalado. Execute: pip install firebase-admin")
            raise

        project_id = os.environ.get("FIREBASE_PROJECT_ID", "").strip() or None

        if not firebase_admin._apps:
            creds_dict = _carregar_credenciais_env()
            creds_path = _encontrar_arquivo_credenciais()

            if creds_dict:
                cred = credentials.Certificate(creds_dict)
                project_id = project_id or creds_dict.get("project_id")
                options = {"projectId": project_id} if project_id else None
                firebase_admin.initialize_app(cred, options=options)
                print(f"✅ Firebase inicializado via variável de ambiente (projeto: {project_id or 'padrão'}).")
            elif creds_path:
                cred = credentials.Certificate(creds_path)
                try:
                    with open(creds_path, "r", encoding="utf-8") as f:
                        project_id = project_id or json.load(f).get("project_id")
                except Exception:
                    pass
                options = {"projectId": project_id} if project_id else None
                firebase_admin.initialize_app(cred, options=options)
                print(f"✅ Firebase inicializado via arquivo {os.path.basename(creds_path)} (projeto: {project_id or 'padrão'}).")
            else:
                # Credenciais padrão do ambiente (Cloud Run / Firebase App Hosting / ADC)
                options = {"projectId": project_id} if project_id else None
                firebase_admin.initialize_app(options=options)
                print(f"✅ Firebase inicializado via ADC nativo (projeto: {project_id or 'padrão'}).")

        if FIRESTORE_DATABASE and FIRESTORE_DATABASE != "(default)":
            _db_client = firestore.client(database_id=FIRESTORE_DATABASE)
        else:
            _db_client = firestore.client()

        return _db_client


def _colecao():
    return get_client().collection(COLLECTION_NAME)


def invalidar_cache():
    """Força recarregamento do Firestore na próxima leitura."""
    global _cache_loaded, _cache_timestamp
    with _cache_lock:
        _cache_loaded = False
        _cache_timestamp = 0.0


def _recarregar_cache_do_firestore():
    """Busca todos os documentos da coleção no Firestore e atualiza o cache local."""
    global _cache_by_id, _cache_serial, _cache_loaded, _cache_timestamp

    docs = _colecao().stream()
    novo_mapa = {}
    novo_serial = {}
    for doc in docs:
        dados = doc.to_dict()
        if not isinstance(dados, dict):
            continue
        doc_id = str(dados.get("id") or doc.id).strip()
        if not doc_id:
            continue
        dados["id"] = doc_id
        novo_mapa[doc_id] = dados
        novo_serial[doc_id] = _serializar_canonico(dados)

    with _cache_lock:
        _cache_by_id = novo_mapa
        _cache_serial = novo_serial
        _cache_loaded = True
        _cache_timestamp = time.monotonic()

    return _ordenar_casos([copy.deepcopy(v) for v in novo_mapa.values()])


def _garantir_cache(forcar=False):
    """Retorna os dados do cache se ainda estiverem frescos; senão consulta o Firestore."""
    with _cache_lock:
        agora = time.monotonic()
        valido = _cache_loaded and (agora - _cache_timestamp) < CACHE_TTL_SECONDS
        if valido and not forcar:
            return _ordenar_casos([copy.deepcopy(v) for v in _cache_by_id.values()])

    return _recarregar_cache_do_firestore()


# ──────────────────────────────────────────────────────────────
# INICIALIZAÇÃO
# ──────────────────────────────────────────────────────────────
def init_db():
    """Inicializa conexão com o Firebase Firestore e aquece o cache inicial."""
    if not usar_firestore():
        return
    try:
        get_client()
        _recarregar_cache_do_firestore()
        print(f"✅ Coleção '{COLLECTION_NAME}' conectada no Firebase Firestore.")
    except Exception as e:
        print(f"❌ Erro ao inicializar Firebase Firestore: {e}")
        raise


# ──────────────────────────────────────────────────────────────
# LEITURA
# ──────────────────────────────────────────────────────────────
def carregar_todos():
    """Carrega todos os registros do Firestore (com cache em memória)."""
    try:
        return _garantir_cache()
    except Exception as e:
        print(f"⚠️ Erro ao carregar herdeiros do Firestore: {e}")
        raise


def carregar_por_id(caso_id):
    """Carrega um caso específico pelo ID."""
    cid = str(caso_id or "").strip().upper()
    if not cid:
        return None
    try:
        with _cache_lock:
            if _cache_loaded and (time.monotonic() - _cache_timestamp) < CACHE_TTL_SECONDS:
                encontrado = _cache_by_id.get(cid)
                if encontrado is not None:
                    return copy.deepcopy(encontrado)

        snap = _colecao().document(cid).get()
        if not snap.exists:
            return None
        dados = snap.to_dict()
        if isinstance(dados, dict):
            dados.setdefault("id", cid)
        return dados
    except Exception as e:
        print(f"⚠️ Erro ao carregar herdeiro {caso_id}: {e}")
        return None


def contar_registros():
    """Retorna a quantidade total de registros na coleção."""
    try:
        with _cache_lock:
            if _cache_loaded and (time.monotonic() - _cache_timestamp) < CACHE_TTL_SECONDS:
                return len(_cache_by_id)
        return len(_recarregar_cache_do_firestore())
    except Exception as e:
        print(f"⚠️ Erro ao contar registros no Firestore: {e}")
        return 0


# ──────────────────────────────────────────────────────────────
# ESCRITA (INCREMENTAL + BATCH)
# ──────────────────────────────────────────────────────────────
def _commit_operacoes_em_lotes(upserts, deletes):
    """
    Aplica upserts [(doc_id, payload)] e deletes [doc_id] em lotes de até 450 operações
    (limite do Firestore é 500 operações por WriteBatch).
    """
    client = get_client()
    col = client.collection(COLLECTION_NAME)

    ops = [("set", doc_id, payload) for doc_id, payload in upserts] + [
        ("delete", doc_id, None) for doc_id in deletes
    ]
    if not ops:
        return

    for i in range(0, len(ops), BATCH_LIMIT):
        chunk = ops[i : i + BATCH_LIMIT]
        batch = client.batch()
        for tipo, doc_id, payload in chunk:
            ref = col.document(doc_id)
            if tipo == "set":
                batch.set(ref, payload)
            else:
                batch.delete(ref)
        batch.commit()


def salvar_todos(dados):
    """
    Sincroniza a lista completa de herdeiros no Firestore de forma incremental:
    - Grava SOMENTE os casos novos ou modificados (economiza cota diária de escritas!)
    - Remove SOMENTE os casos que saíram da lista
    """
    global _cache_by_id, _cache_serial, _cache_loaded, _cache_timestamp

    try:
        # Garante que temos a referência atual do banco para calcular o diff exato
        with _cache_lock:
            precisa_carregar = not _cache_loaded
        if precisa_carregar:
            _recarregar_cache_do_firestore()

        novos_map = {}
        novos_serial = {}
        for caso in dados:
            if not isinstance(caso, dict):
                continue
            caso_id = str(caso.get("id") or "").strip()
            if not caso_id:
                continue
            limpo = _limpar_para_firestore(caso)
            limpo["id"] = caso_id
            novos_map[caso_id] = limpo
            novos_serial[caso_id] = _serializar_canonico(limpo)

        with _cache_lock:
            ids_antigos = set(_cache_by_id.keys())
            seriais_antigos = dict(_cache_serial)

        ids_novos = set(novos_map.keys())
        ids_remover = sorted(ids_antigos - ids_novos)
        upserts = [
            (cid, novos_map[cid])
            for cid in sorted(ids_novos)
            if seriais_antigos.get(cid) != novos_serial[cid]
        ]

        _commit_operacoes_em_lotes(upserts, ids_remover)

        with _cache_lock:
            _cache_by_id = novos_map
            _cache_serial = novos_serial
            _cache_loaded = True
            _cache_timestamp = time.monotonic()
    except Exception as e:
        print(f"❌ Erro ao salvar herdeiros no Firestore: {e}")
        raise


def salvar_caso(caso):
    """Salva/atualiza um único caso no Firestore."""
    caso_id = str((caso or {}).get("id") or "").strip()
    if not caso_id:
        return

    try:
        limpo = _limpar_para_firestore(caso)
        limpo["id"] = caso_id
        _colecao().document(caso_id).set(limpo)

        with _cache_lock:
            if _cache_loaded:
                _cache_by_id[caso_id] = limpo
                _cache_serial[caso_id] = _serializar_canonico(limpo)
    except Exception as e:
        print(f"❌ Erro ao salvar caso {caso_id} no Firestore: {e}")
        raise


def deletar_caso(caso_id):
    """Remove um caso do Firestore."""
    cid = str(caso_id or "").strip().upper()
    if not cid:
        return False

    try:
        ref = _colecao().document(cid)
        existe = ref.get().exists
        if existe:
            ref.delete()

        with _cache_lock:
            if _cache_loaded:
                _cache_by_id.pop(cid, None)
                _cache_serial.pop(cid, None)
        return existe
    except Exception as e:
        print(f"❌ Erro ao deletar caso {caso_id} no Firestore: {e}")
        return False


# ──────────────────────────────────────────────────────────────
# ESTATÍSTICAS
# ──────────────────────────────────────────────────────────────
def stats():
    """Retorna estatísticas por status."""
    result = {
        "fila_espera": 0,
        "em_producao": 0,
        "enviado_assinatura": 0,
        "concluido": 0,
        "total": 0,
    }
    try:
        casos = _garantir_cache()
        for c in casos:
            st = str(c.get("status") or "fila_espera").lower()
            if st in result:
                result[st] += 1
            else:
                result["fila_espera"] += 1
            result["total"] += 1
        return result
    except Exception as e:
        print(f"⚠️ Erro ao calcular stats no Firestore: {e}")
        return result


# ──────────────────────────────────────────────────────────────
# MIGRAÇÃO JSON → FIRESTORE
# ──────────────────────────────────────────────────────────────
def migrar_de_json(dados_json):
    """Importa lista de casos de um JSON para o Firestore em lotes (bulk upsert)."""
    global _cache_by_id, _cache_serial, _cache_loaded, _cache_timestamp

    if not dados_json:
        return 0

    try:
        upserts = []
        for caso in dados_json:
            if not isinstance(caso, dict):
                continue
            caso_id = str(caso.get("id") or "").strip()
            if not caso_id:
                continue
            limpo = _limpar_para_firestore(caso)
            limpo["id"] = caso_id
            upserts.append((caso_id, limpo))

        _commit_operacoes_em_lotes(upserts, [])

        with _cache_lock:
            if _cache_loaded:
                for cid, limpo in upserts:
                    _cache_by_id[cid] = limpo
                    _cache_serial[cid] = _serializar_canonico(limpo)
            else:
                _cache_by_id = {cid: limpo for cid, limpo in upserts}
                _cache_serial = {cid: _serializar_canonico(limpo) for cid, limpo in upserts}
                _cache_loaded = True
                _cache_timestamp = time.monotonic()

        print(f"✅ Migração concluída: {len(upserts)} registros importados para o Firebase Firestore.")
        return len(upserts)
    except Exception as e:
        print(f"❌ Erro na migração JSON → Firestore: {e}")
        raise
