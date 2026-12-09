{{- define "af.pinned" -}}
{{- if not (regexMatch "^[a-z0-9./_:-]+@sha256:[a-f0-9]{64}$" .ref) }}
{{- fail (printf "images.%s must be pinned by digest (repository:tag@sha256:…), got %q" .name .ref) }}
{{- end }}
{{- .ref }}
{{- end -}}
{{- define "af.labels" -}}
app.kubernetes.io/part-of: agent-factory
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
{{- define "af.proof" -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace "agent-factory-gateway-proof" }}
{{- if and $existing (index $existing.data "secret") }}{{ index $existing.data "secret" | b64dec | trim }}{{ else }}{{ randAlphaNum 64 | sha256sum }}{{ end }}
{{- end -}}
{{- define "af.secure" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end -}}
