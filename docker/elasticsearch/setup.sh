#!/usr/bin/env bash
# Выполняется вручную один раз на новом томе Elasticsearch.
set -euo pipefail

for value in "$ELASTIC_PASSWORD" "$KIBANA_PASSWORD" "$LOGSTASH_PASSWORD"; do
  [[ "$value" =~ ^[a-zA-Z0-9_-]{20,}$ ]] || {
    echo 'Для ELK нужны пароли из 20+ символов A-Z a-z 0-9 _ -' >&2
    exit 1
  }
done
if [[ "$ELASTIC_PASSWORD" == "$KIBANA_PASSWORD" || "$ELASTIC_PASSWORD" == "$LOGSTASH_PASSWORD" || "$KIBANA_PASSWORD" == "$LOGSTASH_PASSWORD" ]]; then
  echo 'Пароли ELK должны различаться' >&2
  exit 1
fi

put() {
  curl -fsS -X PUT -H 'Content-Type: application/json' --data-binary @- \
    -K <(printf 'user = "elastic:%s"\n' "$ELASTIC_PASSWORD") \
    "http://localhost:9200/$1" -o /dev/null
}

put _security/role/django_logs_writer <<'JSON'
{
  "cluster": ["monitor"],
  "indices": [{
    "names": ["django-logs-*"],
    "privileges": ["create_doc", "auto_configure"]
  }]
}
JSON
printf '{"password":"%s","roles":["django_logs_writer"]}' "$LOGSTASH_PASSWORD" |
  put _security/user/django_logstash
printf '{"password":"%s"}' "$KIBANA_PASSWORD" |
  put _security/user/kibana_system/_password

put _index_template/django-logs <<'JSON'
{
  "index_patterns": ["django-logs-*"],
  "template": {
    "settings": {"number_of_replicas": 0},
    "mappings": {
      "dynamic": false,
      "properties": {
        "@timestamp": {"type": "date"},
        "timestamp": {"type": "date"},
        "level": {"type": "keyword"},
        "logger": {"type": "keyword"},
        "message": {"type": "keyword"},
        "event": {"type": "keyword"},
        "user_id": {"type": "long"},
        "symbol": {"type": "keyword"},
        "provider": {"type": "keyword"},
        "task_id": {"type": "keyword"},
        "tags": {"type": "keyword"}
      }
    }
  }
}
JSON
echo 'Сервисные учётные записи и шаблон django-logs готовы'
