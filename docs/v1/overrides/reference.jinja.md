{% set blob = "https://github.com/openai/openai-agents-python/blob" -%}
{% set release = tag.split("-", 1)[-1] -%}
{% set label = module.rsplit(".", 1) | join(".<wbr>") if module.count(".") > 2 else module -%}
{% set link %}[<code>{{ label }}</code>]({{ blob }}/v1-alpha/{{ source }}){% endset -%}
<a id="{{ anchor }}"></a>

{% if released -%}
> This reference follows {{ link }} on `v1-alpha`. Check the [{{ release }} source]({{ blob }}/{{ tag }}/{{ source }}) for released APIs.
{% else -%}
> {{ release | capitalize }} does not include {{ link }}. On Linux x86-64, [build `v1-alpha` from source]({{ blob }}/v1-alpha/native/codex/README.md#build-from-source).
{% endif %}
{% if body -%}
{{ body }}
{% else -%}
::: {{ module }}
{% endif %}
