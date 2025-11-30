import os
import pprint
import pandas as pd
from typing import List

market_status_codes_open = {
    "AQUIS": [5308427],
    "BME": [5832713, 5832756],
    "CBOE": [12255233],
    "TURQUOISE": [7608181]
}

def extract_order_book_gz_files(directory: str) -> List:
    """
    List all .gz files in the given directory and its subdirectories.
    Params:
      - directory: The root directory to search.
    Returns:
        - A list of paths to .gz files.
    """
    order_book_files = []
    for root, _, files in os.walk(directory):
        for file in files:
            if file.endswith(".gz"):
                order_book_files.append(os.path.join(root, file))

    return order_book_files

def extract_info_from_file_name(file_name: str) -> dict:
    """
    Extract information from the given .gz file name.
    Params:
      - file_name: The name of the .gz file.
    Returns:
      - A dictionary with extracted information.
    """
    base_name = os.path.basename(file_name)
    parts = base_name.split('_')
    info = {
        "date": parts[1],
        "type": parts[0],
        "isin": parts[2],
        "ticker": parts[3],
        "mic": parts[4],
    }
    return info

def arbitrable_isin(isin: str, dictionary: dict) -> bool:
    """
    Params:
      - isin: The ISIN to check.
    """

if __name__ == "__main__":
    dictionary_to_fill = {}
    DATA_SMALL = "DATA_BIG"
    qte_datafrapme = pd.DataFrame()
    order_book_files = extract_order_book_gz_files(DATA_SMALL)
    for file in order_book_files:
        info = extract_info_from_file_name(file)
        isin = info["isin"]
        file_type = info["type"]
        mic = info["mic"]
        if isin not in dictionary_to_fill:
            dictionary_to_fill[isin] = {}
        if mic not in dictionary_to_fill[isin]:
            dictionary_to_fill[isin][mic] = {}
        dictionary_to_fill[isin][mic][file_type] = file

    # Verify that every ISIN has more than one MIC if not display a warning and remove it from the dictionary
    for isin in list(dictionary_to_fill.keys()):
        if len(dictionary_to_fill[isin]) < 2:
            print(f"Warning: ISIN {isin} has less than two MICs. Removing from dictionary.")
            del dictionary_to_fill[isin]

    print("Filled Dictionary:")
    # pprint.pprint(dictionary_to_fill)
