"""Lossless compact spelling of a JSON schema for DeepSeek text instructions."""
import json

KEYS = {'type':'t','properties':'p','required':'r','items':'i','enum':'e',
        'maxItems':'maxN','minItems':'minN','maxLength':'maxL','minLength':'minL',
        'minimum':'min','maximum':'max','additionalProperties':'extra'}
TYPES = {'object':'obj','array':'arr','string':'str','integer':'int','number':'num','boolean':'bool','null':'null'}


def compact_schema(schema):
    if set(schema)=={'type'}:
        value=schema['type']
        return [TYPES.get(t,t) for t in value] if isinstance(value,list) else TYPES.get(value,value)
    out={}
    for key,value in schema.items():
        short=KEYS.get(key,key)
        if key=='properties':value={name:compact_schema(s) for name,s in value.items()}
        elif key=='items' and isinstance(value,dict):value=compact_schema(value)
        elif key=='type':value=[TYPES.get(t,t) for t in value] if isinstance(value,list) else TYPES.get(value,value)
        elif key=='required' and value==list(schema.get('properties',{})):value='*'
        elif key in {'anyOf','oneOf','allOf'}:value=[compact_schema(s) for s in value]
        out[short]=value
    return out


def expand_schema(compact):
    keys={v:k for k,v in KEYS.items()};types={v:k for k,v in TYPES.items()}
    if isinstance(compact,str):return {'type':types.get(compact,compact)}
    if isinstance(compact,list):return {'type':[types.get(t,t) for t in compact]}
    out={}
    for key,value in compact.items():
        full=keys.get(key,key)
        if full=='properties':value={name:expand_schema(s) for name,s in value.items()}
        elif full=='items':value=expand_schema(value)
        elif full=='type':value=[types.get(t,t) for t in value] if isinstance(value,list) else types.get(value,value)
        elif full=='required' and value=='*':value=list(compact.get('p',{}))
        elif full in {'anyOf','oneOf','allOf'}:value=[expand_schema(s) for s in value]
        out[full]=value
    return out


def example_response(schema):
    kind=schema.get('type')
    if isinstance(kind,list):
        if 'null' in kind:return None
        kind=kind[0]
    if kind=='object':
        return {name:('正常回覆' if name=='reply' else example_response(value))
                for name,value in schema.get('properties',{}).items() if name in schema.get('required',[])}
    if kind=='array':return []
    if 'enum' in schema:return schema['enum'][0]
    return {'string':'','integer':1,'number':1,'boolean':False,'null':None}.get(kind)


def contract_prompt(schema):
    compact=compact_schema(schema)
    # New/unsupported schema shapes must never silently lose constraints.
    if expand_schema(compact)!=schema:raise ValueError('Compact schema lost constraints')
    encoded=json.dumps(compact,ensure_ascii=False,separators=(',',':'))
    example=json.dumps(example_response(schema),ensure_ascii=False,separators=(',',':'))
    instruction='\n只輸出完整 JSON，不要 Markdown；reply 不得空白，直接提問正常回答，主動安靜時填 SKIP。'
    short=(instruction+'\nSCHEMA縮寫：t=type,p=properties,r=required(*=all properties),i=items,e=enum,'
           'maxN/minN=maxItems/minItems,maxL/minL=maxLength/minLength,min/max=minimum/maximum,extra=additionalProperties;'
           'obj/arr/str/int/num/bool=object/array/string/integer/number/boolean。'
           '單一字串或型別陣列是type簡寫。使用p內原欄位名回答，勿輸出縮寫；原學習及證據規則不變。'
           '\nSCHEMA:'+encoded+'\n無更新格式例（reply依問題填）：'+example)
    plain=instruction+'\nSCHEMA:'+json.dumps(schema,ensure_ascii=False,separators=(',',':'))
    # Small contracts should not pay for a larger abbreviation legend.
    return min((short,plain),key=len)
