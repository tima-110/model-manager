import json
from pathlib import Path

DATA_DIR = Path("/home/castor/.local/share/model-manager")

def load_json(filename):
    with open(DATA_DIR / filename, 'r') as f:
        return json.load(f)

def main():
    aliases = load_json("model_aliases.json")
    scores = load_json("model_scores.json")
    aa_models = scores.get("providers", {}).get("AA", {}).get("models", {})
    
    openrouter_data = load_json("openrouter_free_models.json")
    nvidia_data = load_json("nvidia_available_models.json")
    ollama_data = load_json("ollama_available_models.json")
    
    openrouter_ids = {m['id'] for m in openrouter_data['models']}
    nvidia_ids = {m['id'] for m in nvidia_data['models']}
    ollama_ids = {m['id'] for m in ollama_data['models']}
    
    results = []
    
    for model_id, model_info in aliases['models'].items():
        display_name = model_info['display_name']
        
        # Check each variant
        for variant_name, variant_info in model_info['variants'].items():
            aa_slug = variant_info['aa_slug']
            provider_ids = variant_info.get('provider_ids', {})
            
            # Check availability in all three providers
            has_openrouter = any(pid in openrouter_ids for pid in provider_ids.get('openrouter', []))
            has_nvidia = any(pid in nvidia_ids for pid in provider_ids.get('nvidia', []))
            has_ollama = any(pid in ollama_ids for pid in provider_ids.get('ollama', []))
            
            if has_openrouter and has_nvidia and has_ollama:
                # AA is the provider score; coding/agentic are no longer inputs.
                score_info = aa_models.get(aa_slug)
                if score_info:
                    aa_score = score_info.get('score')
                    if aa_score is not None and aa_score > 40:
                        results.append({
                            "model": display_name,
                            "variant": variant_name,
                            "aa_score": aa_score,
                            "aa_slug": aa_slug
                        })
    
    if not results:
        print("No models found matching all criteria.")
        return
        
    print(f"{'Model':<30} | {'Variant':<15} | {'AA':<12}")
    print("-" * 60)
    for res in results:
        print(f"{res['model']:<30} | {res['variant']:<15} | {res['aa_score']:<12}")

if __name__ == "__main__":
    main()
