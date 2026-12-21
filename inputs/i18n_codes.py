import urllib.request, json

code = input("ISO2: ").strip().upper()
data = json.loads(urllib.request.urlopen("https://cdn.jsdelivr.net/npm/i18n-iso-countries/langs/en.json").read())
print(json.dumps({code: data["countries"].get(code)}, indent=2))