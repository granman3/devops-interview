{{- define "app.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "app.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "app.selectorLabels" -}}
app.kubernetes.io/name: {{ include "app.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "app.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{ include "app.selectorLabels" . }}
app.kubernetes.io/version: {{ regexReplaceAll "[^-A-Za-z0-9_.]" (.Values.image.tag | default .Chart.AppVersion) "_" | trunc 63 | trimAll "-_." | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "app.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}

{{- define "app.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "app.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "app.secretName" -}}
{{- default (include "app.fullname" .) .Values.existingSecret -}}
{{- end -}}

{{/* Every queue the API can publish to, deduplicated, for the worker's --queues flag. */}}
{{- define "app.workerQueues" -}}
{{- list .Values.queues.increment .Values.queues.aggregate | uniq | join "," -}}
{{- end -}}

{{/* Env shared by the api and worker containers. */}}
{{- define "app.env" -}}
- name: INCREMENT_QUEUE
  value: {{ .Values.queues.increment | quote }}
- name: AGGREGATE_QUEUE
  value: {{ .Values.queues.aggregate | quote }}
{{- range $k, $v := .Values.extraEnv }}
{{- if has $k (list "INCREMENT_QUEUE" "AGGREGATE_QUEUE" "DATABASE_URI" "REDIS_URI" "CELERY_BROKER_URL") }}
{{- fail (printf "extraEnv.%s is set by the chart; use the matching queues.*, postgres.*, redis.*, rabbitmq.* or existingSecret values instead" $k) }}
{{- end }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- end -}}

{{/* Pod-level settings shared by both workloads. */}}
{{- define "app.podSpecCommon" -}}
serviceAccountName: {{ include "app.serviceAccountName" . }}
automountServiceAccountToken: {{ .Values.serviceAccount.automountToken }}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- end -}}

{{/*
"<fullname>-<component>". The fullname is cut first so the result stays within the 63-character
limit on Service names (Helm allows 53-character release names, so a plain "-api" suffix can overflow).
Call with (dict "root" $ "component" "api").
*/}}
{{- define "app.componentName" -}}
{{- $max := sub 62 (len .component) | int -}}
{{- printf "%s-%s" (include "app.fullname" .root | trunc $max | trimSuffix "-") .component -}}
{{- end -}}

{{- define "app.apiName" -}}
{{- include "app.componentName" (dict "root" . "component" "api") -}}
{{- end -}}

{{- define "app.workerName" -}}
{{- include "app.componentName" (dict "root" . "component" "worker") -}}
{{- end -}}

{{/*
Percent-encode a value for the user, password or path part of a URI. urlquery writes a space as "+",
which URI parsers (SQLAlchemy, kombu) read back as a literal plus, so turn it into %20. A literal "+"
is already escaped to %2B by then.
*/}}
{{- define "app.urlEscape" -}}
{{- . | toString | urlquery | replace "+" "%20" -}}
{{- end -}}
