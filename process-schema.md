```mermaid
flowchart LR
    %% Definice stylů
    classDef trigger fill:#fce4ec,stroke:#880e4f,stroke-width:2px;
    classDef process fill:#e3f2fd,stroke:#0d47a1,stroke-width:1px;
    classDef ai fill:#f3e5f5,stroke:#4a148c,stroke-width:2px,stroke-dasharray: 5 5;
    classDef tool fill:#e8f5e9,stroke:#1b5e20,stroke-width:1px;

    %% Fáze 1: Vstup
    subgraph Input_Phase [Fáze 1: Příjem a příprava]
        T1([Gmail: Nový email]) --> P1[Normalizace textu]
        S1[(Google Sheets: Definice urgence)] --> P2
        P1 --> P2[Sjednocení dat]
    end

    %% Fáze 2: Rozhodování
    subgraph Decision_Phase [Fáze 2: Klasifikace priority]
        P2 --> P3[Transformace na Prompt]
        P3 --> AI1{{"LLM Klasifikátor<br/>(Gemma 4 E2B)"}}
    end

    %% Fáze 3: Větvení (Routing)
    subgraph Routing_Phase [Fáze 3: Specializovaní Agenti]
        AI1 -->|Vysoká| A1[Agent: URGENT]
        AI1 -->|Střední| A2[Agent: SEMI-URGENT]
        AI1 -->|Nízká| A3[Agent: OSTATNÍ / PŘÁTELÉ]
    end

    %% Fáze 4: Akce a Nástroje
    subgraph Action_Phase [Fáze 4: Exekuce a výstupy]
        A1 --> AI_Main{{"Hlavní Agent<br/>(Gemma 4 26B A4B)"}}
        A2 --> AI_Main
        A3 --> AI_Main
        
        AI_Main --> Tool1[Discord: Schvalovaci GUI]
        Tool1 --> Tool1A{Operator}
        Tool1A -->|Schvalit| Tool2[Gmail: Vytvorit koncept]
        Tool1A -->|Upravit modal| Tool2
        Tool1A -->|Zamitnout| Tool5[Feedback log]
        AI_Main --> Tool3[Task Manager: Nový úkol]
        AI_Main --> Tool4[(Google Sheets: Logování)]
    end

    %% Finální krok
    Tool2 --> P4[Gmail: Přidat štítek]
    
    %% Přiřazení tříd
    class T1 trigger;
    class P1,P2,P3,P4 process;
    class AI1,AI_Main,A1,A2,A3 ai;
    class Tool1,Tool1A,Tool2,Tool3,Tool4,Tool5,S1 tool;
```
