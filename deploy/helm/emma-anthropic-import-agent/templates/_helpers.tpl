{{- define "agent.fullname" -}}
{{- .Release.Name | trunc 52 | trimSuffix "-" -}}
{{- end -}}

{{- define "agent.labels" -}}
app.kubernetes.io/name: emma-anthropic-import-agent
app.kubernetes.io/instance: {{ .Release.Name | quote }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end -}}

{{/* Pod template metadata: podLabels merged under the chart labels (a chart label wins), and podAnnotations. Every value is a quoted string. */}}
{{- define "agent.podMetadata" -}}
{{- $labels := merge (fromYaml (include "agent.labels" .)) (.Values.podLabels | default dict) -}}
labels:
  {{- range $name, $value := $labels }}
  {{ $name | quote }}: {{ $value | toString | quote }}
  {{- end }}
{{- with .Values.podAnnotations }}
annotations:
  {{- range $name, $value := . }}
  {{ $name | quote }}: {{ $value | toString | quote }}
  {{- end }}
{{- end }}
{{- end -}}

{{- define "agent.image" -}}
{{- $digest := required "image.digest is required: set it to the sha256 digest of the released image" .Values.image.digest -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
{{- fail "image.digest must look like sha256:<64 hex characters>" -}}
{{- end -}}
{{- printf "%s:%s@%s" .Values.image.repository .Values.image.tag $digest -}}
{{- end -}}

{{/* Minute of the day (0-359) from the agent's formula: first 4 bytes of sha256(endpoint\nbucket\nprefix), big-endian, mod 360. */}}
{{- define "agent.minuteOfDay" -}}
{{- $b := .Values.agent.bucket -}}
{{- $hex := sha256sum (printf "%s\n%s\n%s" $b.endpointUrl $b.name $b.prefix) | trunc 8 -}}
{{- mod (int64 (printf "0x%s" $hex)) 360 -}}
{{- end -}}

{{- define "agent.schedule" -}}
{{- if .Values.agent.runTime -}}
{{- if not (regexMatch "^([01][0-9]|2[0-3]):[0-5][0-9]$" .Values.agent.runTime) -}}
{{- fail "agent.runTime must be HH:MM (UTC)" -}}
{{- end -}}
{{- $parts := splitList ":" .Values.agent.runTime -}}
{{- printf "%d %d * * *" (int (index $parts 1 | trimPrefix "0")) (int (index $parts 0 | trimPrefix "0")) -}}
{{- else -}}
{{- $m := int (include "agent.minuteOfDay" .) -}}
{{- printf "%d %d * * *" (mod $m 60) (div $m 60) -}}
{{- end -}}
{{- end -}}

{{- define "agent.env" -}}
{{- $a := .Values.agent -}}
{{- $src := $a.key.source -}}
{{- if not (has $src (list "env" "aws-secrets-manager" "azure-key-vault")) -}}
{{- fail "agent.key.source must be env, aws-secrets-manager or azure-key-vault" -}}
{{- end -}}
- name: AGENT_KEY_SOURCE
  value: {{ $src | quote }}
{{- if eq $src "env" }}
- name: AGENT_KEY_ENV_VAR
  value: {{ $a.key.envVar | quote }}
- name: {{ $a.key.envVar }}
  valueFrom:
    secretKeyRef:
      name: {{ required "agent.key.existingSecret is required for the env key source" $a.key.existingSecret }}
      key: {{ $a.key.existingSecretKey }}
{{- else if eq $src "aws-secrets-manager" }}
- name: AGENT_KEY_AWS_SECRET_ID
  value: {{ required "agent.key.awsSecretId is required" $a.key.awsSecretId | quote }}
- name: AGENT_KEY_AWS_REGION
  value: {{ required "agent.key.awsRegion is required" $a.key.awsRegion | quote }}
{{- else }}
- name: AGENT_KEY_AZURE_VAULT_URL
  value: {{ required "agent.key.azureVaultUrl is required" $a.key.azureVaultUrl | quote }}
- name: AGENT_KEY_AZURE_SECRET_NAME
  value: {{ required "agent.key.azureSecretName is required" $a.key.azureSecretName | quote }}
{{- end }}
- name: AGENT_BUCKET_ENDPOINT_URL
  value: {{ required "agent.bucket.endpointUrl is required" $a.bucket.endpointUrl | quote }}
- name: AGENT_BUCKET_REGION
  value: {{ $a.bucket.region | quote }}
- name: AGENT_BUCKET_VIRTUAL_HOSTED
  value: {{ $a.bucket.virtualHosted | quote }}
- name: AGENT_BUCKET_NAME
  value: {{ required "agent.bucket.name is required" $a.bucket.name | quote }}
{{- if $a.bucket.prefix }}
- name: AGENT_BUCKET_PREFIX
  value: {{ $a.bucket.prefix | quote }}
{{- end }}
- name: AGENT_BUCKET_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ required "agent.bucket.existingSecret is required" $a.bucket.existingSecret }}
      key: {{ $a.bucket.accessKeyIdKey }}
- name: AGENT_BUCKET_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $a.bucket.existingSecret }}
      key: {{ $a.bucket.secretAccessKeyKey }}
- name: AGENT_BACKFILL_START_DATE
  value: {{ required "agent.backfillStartDate is required (YYYY-MM-DD)" $a.backfillStartDate | quote }}
{{- if $a.runTime }}
- name: AGENT_RUN_TIME
  value: {{ $a.runTime | quote }}
{{- end }}
{{- if $a.caBundle }}
- name: AGENT_CA_BUNDLE
  value: {{ $a.caBundle | quote }}
{{- end }}
{{- if $a.proxy.https }}
- name: HTTPS_PROXY
  value: {{ $a.proxy.https | quote }}
{{- end }}
{{- if $a.proxy.http }}
- name: HTTP_PROXY
  value: {{ $a.proxy.http | quote }}
{{- end }}
{{- if $a.proxy.noProxy }}
- name: NO_PROXY
  value: {{ $a.proxy.noProxy | quote }}
{{- end }}
{{- end -}}

{{- define "agent.podSpec" -}}
{{- $root := .root -}}
restartPolicy: Never
serviceAccountName: {{ if $root.Values.serviceAccount.create }}{{ default (include "agent.fullname" $root) $root.Values.serviceAccount.name }}{{ else }}{{ default "default" $root.Values.serviceAccount.name }}{{ end }}
automountServiceAccountToken: false
{{- with $root.Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile:
    type: RuntimeDefault
containers:
  - name: agent
    image: {{ include "agent.image" $root | quote }}
    imagePullPolicy: {{ $root.Values.imagePullPolicy }}
    args:
      {{- range .args }}
      - {{ . | quote }}
      {{- end }}
    env:
      {{- include "agent.env" $root | nindent 6 }}
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    resources:
      {{- toYaml $root.Values.resources | nindent 6 }}
    volumeMounts:
      - name: tmp
        mountPath: /tmp
      {{- with $root.Values.extraVolumeMounts }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
volumes:
  - name: tmp
    emptyDir:
      sizeLimit: {{ $root.Values.tmpSizeLimit | quote }}
  {{- with $root.Values.extraVolumes }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- with $root.Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $root.Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $root.Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
