{{- define "collector.labels" -}}
{{- range $k, $v := .Values.selector }}
{{ $k }}: {{ $v | quote }}
{{- end }}
app.kubernetes.io/managed-by: agent-factory
agent-factory.io/factory-id: {{ required "factoryId is required" .Values.factoryId | quote }}
agent-factory.io/product-id: {{ required "productId is required" .Values.productId | quote }}
agent-factory.io/role: telemetry-collector
{{- end -}}
