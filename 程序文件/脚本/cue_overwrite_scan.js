'use strict';

const fs = require('fs');

function fail(message) {
    process.stdout.write(JSON.stringify({ error: message }));
    process.exit(2);
}

let acorn;
try {
    const source = process.binding('natives')['internal/deps/acorn/acorn/dist/acorn'];
    const module = { exports: {} };
    new Function('exports', 'module', source)(module.exports, module);
    acorn = module.exports;
} catch (error) {
    fail(`Node 内置 Acorn 不可用：${error.message}`);
}

let cueMapGlobal = true;
const GLOBAL_OBJECT_NAMES = new Set(['window', 'globalThis', 'self']);
const GLOBAL_IDENTIFIER_NAMES = new Set([...GLOBAL_OBJECT_NAMES, 'Object', 'Reflect']);
const DEFAULT_OBJECT_STATES = new Map([
    ...[...GLOBAL_OBJECT_NAMES].map(name => [name, 'global']),
    ...['Object', 'Reflect'].map(name => [name, 'truthy']),
]);
const classicGlobalLexical = new Set();
const classicGlobalConstants = new Map();
const classicGlobalLexicalStates = new Map();
const classicGlobalObjectStates = new Map();

class Scope {
    constructor(parent, type, bindsThis = false) {
        this.parent = parent;
        this.type = type;
        this.bindsThis = bindsThis;
        this.strict = parent ? parent.strict : false;
        this.isModule = parent ? parent.isModule : false;
        this.cueMapModule = parent ? parent.cueMapModule : false;
        if (type === 'class' || type === 'static') this.strict = true;
        this.bindings = new Set();
        this.varBindings = new Set();
        this.lexicalBindings = new Set();
        this.objectStates = new Map();
        this.constants = new Map();
    }

    declare(name) {
        if (name) this.bindings.add(name);
    }

    shadow(name) {
        if (!name) return;
        this.bindings.add(name);
        this.constants.set(name, null);
    }
}

function constantValue(scope, name) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) return current.constants.get(name) || null;
    }
    return null;
}

function hasUseStrict(body) {
    if (!body || !Array.isArray(body)) return false;
    for (const statement of body) {
        if (statement.type !== 'ExpressionStatement' || !statement.expression
                || statement.expression.type !== 'Literal'
                || typeof statement.expression.value !== 'string') break;
        if (statement.expression.value === 'use strict') return true;
    }
    return false;
}

function patternIdentifiers(node, out = []) {
    if (!node) return out;
    if (node.type === 'Identifier') {
        out.push(node);
    } else if (node.type === 'RestElement') {
        patternIdentifiers(node.argument, out);
    } else if (node.type === 'AssignmentPattern') {
        patternIdentifiers(node.left, out);
    } else if (node.type === 'ArrayPattern') {
        for (const element of node.elements) patternIdentifiers(element, out);
    } else if (node.type === 'ObjectPattern') {
        for (const property of node.properties) {
            if (property.type === 'RestElement') patternIdentifiers(property.argument, out);
            else patternIdentifiers(property.value, out);
        }
    }
    return out;
}

function declarePattern(node, scope, varBinding = false) {
    for (const id of patternIdentifiers(node)) {
        scope.shadow(id.name);
        if (varBinding) scope.varBindings.add(id.name);
        else if (scope.type === 'program') scope.lexicalBindings.add(id.name);
    }
}

function declareImport(node, scope) {
    for (const specifier of node.specifiers || []) {
        if (specifier.local && specifier.local.type === 'Identifier') {
            scope.shadow(specifier.local.name);
            if (scope.type === 'program') scope.lexicalBindings.add(specifier.local.name);
        }
    }
}

function nearestVarScope(scope) {
    let current = scope;
    while (current && !['program', 'function', 'static'].includes(current.type)) {
        current = current.parent;
    }
    return current;
}

function isGlobalReference(scope, name) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) {
            if (current.isModule) return false;
            return current.type === 'program';
        }
    }
    return true;
}

function isGlobalObjectReference(scope, name) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) {
            const state = current.objectStates.get(name);
            if (state) return state === 'global';
            if (current.lexicalBindings.has(name)) return false;
            if (current.type === 'program' && !current.isModule && current.varBindings.has(name)) {
                return (classicGlobalObjectStates.get(name)
                    || DEFAULT_OBJECT_STATES.get(name) || 'unknown') === 'global';
            }
            return false;
        }
    }
    return (classicGlobalObjectStates.get(name)
        || DEFAULT_OBJECT_STATES.get(name) || 'unknown') === 'global';
}

function isGlobalNamespaceReference(scope, name) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) {
            if (current.type !== 'program' || current.isModule) return false;
            const state = current.objectStates.get(name);
            return state === undefined || state === 'truthy';
        }
    }
    return true;
}

function globalObjectState(node, name, scope) {
    if (node === null || node === undefined) return 'falsy';
    if (node.type === 'ThisExpression') return thisIsGlobal(scope) ? 'global' : 'falsy';
    if (node.type === 'Identifier') {
        if (isGlobalObjectReference(scope, node.name)) return 'global';
        if (GLOBAL_IDENTIFIER_NAMES.has(node.name)
                && isGlobalNamespaceReference(scope, node.name)) return 'truthy';
        return 'unknown';
    }
    if (node.type === 'Literal') {
        if (node.value === null) return 'nullish';
        if (node.value === false || node.value === 0 || node.value === '') return 'falsy';
        return 'truthy';
    }
    if (['ObjectExpression', 'ArrayExpression', 'FunctionExpression',
         'ArrowFunctionExpression', 'ClassExpression'].includes(node.type)) return 'truthy';
    if (node.type === 'UnaryExpression') {
        if (node.operator === 'void') return 'nullish';
        if (node.operator === '!' || node.operator === 'typeof') return 'truthy';
    }
    return 'unknown';
}

function nearestObjectBindingScope(scope, name) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) return current;
    }
    return null;
}

function applyObjectState(current, operator, rhs) {
    if (operator === 'update') return 'falsy';
    if (operator === '=') return rhs;
    if (operator === '||=') {
        return current === 'falsy' || current === 'nullish' ? rhs : current;
    }
    if (operator === '&&=') {
        return current === 'truthy' || current === 'global' ? rhs : current;
    }
    if (operator === '??=') {
        return current === 'nullish' ? rhs : current;
    }
    return 'unknown';
}

function updateObjectState(name, value, scope, operator = '=') {
    const target = nearestObjectBindingScope(scope, name);
    let current;
    if (target) {
        current = target.objectStates.get(name);
        if (!current && target.type === 'program' && !target.isModule
                && target.varBindings.has(name)) {
            current = classicGlobalObjectStates.get(name)
                || DEFAULT_OBJECT_STATES.get(name) || 'unknown';
        }
        if (!current) current = 'unknown';
    } else {
        current = classicGlobalObjectStates.get(name)
            || DEFAULT_OBJECT_STATES.get(name) || 'unknown';
    }
    const next = applyObjectState(current, operator, globalObjectState(value, name, scope));
    if (target) target.objectStates.set(name, next);
    else classicGlobalObjectStates.set(name, next);
}

function writesCueMapBinding(scope) {
    return cueMapGlobal || scope.cueMapModule;
}

function writesCueMapName(scope, name) {
    if (!writesCueMapBinding(scope)) return false;
    if (isGlobalReference(scope, name)) return true;
    if (cueMapGlobal) return false;
    for (let current = scope; current; current = current.parent) {
        if (current.bindings.has(name)) {
            return current.type === 'program' && current.isModule && current.cueMapModule;
        }
    }
    return false;
}

function thisIsGlobal(scope) {
    for (let current = scope; current; current = current.parent) {
        if (current.bindsThis) return false;
    }
    return true;
}

function propertyName(node) {
    if (!node) return null;
    if (node.type === 'Identifier') return node.name;
    if (node.type === 'Literal') return String(node.value);
    if (node.type === 'TemplateLiteral' && node.expressions.length === 0) {
        return node.quasis[0].value.cooked;
    }
    return null;
}

function stringValue(node, scope) {
    if (!node) return null;
    if (node.type === 'Literal' && typeof node.value === 'string') return node.value;
    if (node.type === 'TemplateLiteral' && node.expressions.length === 0) {
        return node.quasis[0].value.cooked;
    }
    if (node.type === 'Identifier') return constantValue(scope, node.name);
    return null;
}

function memberPropertyName(node, scope) {
    return node.computed ? stringValue(node.property, scope) : propertyName(node.property);
}

function memberTargetsCueMap(node, scope) {
    if (!node || node.type !== 'MemberExpression') return false;
    if (!cueMapGlobal) return false;
    if (memberPropertyName(node, scope) !== 'C') return false;
    if (node.object.type === 'ThisExpression') return thisIsGlobal(scope);
    if (node.object.type !== 'Identifier') return false;
    return isGlobalObjectReference(scope, node.object.name);
}

function globalObjectTarget(node, scope) {
    if (!node || !cueMapGlobal) return false;
    if (node.type === 'ThisExpression') return thisIsGlobal(scope);
    return node.type === 'Identifier'
        && isGlobalObjectReference(scope, node.name);
}

function objectHasCueProperty(node, scope) {
    if (!node || node.type !== 'ObjectExpression') return false;
    return node.properties.some(property => {
        if (property.type === 'SpreadElement') return objectHasCueProperty(property.argument, scope);
        return property.type === 'Property'
            && (property.computed ? stringValue(property.key, scope) : propertyName(property.key)) === 'C';
    });
}

function globalNamespace(node, scope, name) {
    if (!node) return false;
    if (node.type === 'Identifier') {
        return node.name === name && isGlobalNamespaceReference(scope, name);
    }
    return node.type === 'MemberExpression' && memberPropertyName(node, scope) === name
        && globalObjectTarget(node.object, scope);
}

function callWritesGlobalCue(node, scope) {
    if (node.type !== 'CallExpression' || !node.callee
            || node.callee.type !== 'MemberExpression') return false;
    const owner = node.callee.object;
    const method = memberPropertyName(node.callee, scope);
    const args = node.arguments || [];
    if (globalNamespace(owner, scope, 'Object') && method === 'assign') {
        return globalObjectTarget(args[0], scope)
            && args.slice(1).some(arg => objectHasCueProperty(arg, scope));
    }
    if (globalNamespace(owner, scope, 'Object') && method === 'defineProperties') {
        return globalObjectTarget(args[0], scope) && objectHasCueProperty(args[1], scope);
    }
    if (globalNamespace(owner, scope, 'Object') && method === 'defineProperty') {
        return globalObjectTarget(args[0], scope) && stringValue(args[1], scope) === 'C';
    }
    if (globalNamespace(owner, scope, 'Reflect') && (method === 'set' || method === 'defineProperty')) {
        return globalObjectTarget(args[0], scope) && stringValue(args[1], scope) === 'C';
    }
    return false;
}

function sourceText(body, node) {
    const text = body.slice(node.start, node.end).replace(/\s+/g, ' ').trim();
    return text.length > 100 ? text.slice(0, 97) + '...' : text;
}

function collectVarDeclarations(node, scope) {
    if (!node || typeof node !== 'object') return;
    if (['FunctionDeclaration', 'FunctionExpression', 'ArrowFunctionExpression',
         'ClassDeclaration', 'ClassExpression'].includes(node.type)) return;
    if (node.type === 'VariableDeclaration') {
        if (node.kind === 'var') {
            for (const declarator of node.declarations) declarePattern(declarator.id, nearestVarScope(scope), true);
        }
        return;
    }
    for (const [key, value] of Object.entries(node)) {
        if (['start', 'end', 'loc'].includes(key)) continue;
        if (Array.isArray(value)) {
            for (const child of value) collectVarDeclarations(child, scope);
        } else if (value && typeof value === 'object') {
            collectVarDeclarations(value, scope);
        }
    }
}

function predeclareStatement(statement, scope) {
    if (!statement) return;
    if (statement.type === 'ExportNamedDeclaration' || statement.type === 'ExportDefaultDeclaration') {
        predeclareStatement(statement.declaration, scope);
        return;
    }
    if (statement.type === 'ImportDeclaration') {
        declareImport(statement, scope);
        return;
    }
    if (statement.type === 'VariableDeclaration' && statement.kind !== 'var') {
        for (const declarator of statement.declarations) declarePattern(declarator.id, scope);
    } else if ((statement.type === 'FunctionDeclaration' || statement.type === 'ClassDeclaration')
               && statement.id) {
        const target = statement.type === 'FunctionDeclaration'
            && scope.type === 'block' && !scope.strict
            ? nearestVarScope(scope) : scope;
        target.shadow(statement.id.name);
    }
}

function predeclareBlock(block, scope) {
    for (const statement of block.body || []) predeclareStatement(statement, scope);
}

function persistClassicGlobals(ast, program) {
    for (const statement of ast.body || []) {
        if (statement.type === 'VariableDeclaration' && statement.kind !== 'var') {
            for (const declarator of statement.declarations) {
                for (const id of patternIdentifiers(declarator.id)) {
                    classicGlobalLexical.add(id.name);
                    if (id.type === 'Identifier') {
                        classicGlobalLexicalStates.set(id.name, program.objectStates.get(id.name)
                            || globalObjectState(declarator.init, id.name, program));
                    }
                }
                if (statement.kind === 'const' && declarator.id.type === 'Identifier') {
                    const value = program.constants.get(declarator.id.name);
                    if (value !== null && value !== undefined) {
                        classicGlobalConstants.set(declarator.id.name, value);
                    }
                }
            }
        } else if (statement.type === 'ClassDeclaration' && statement.id) {
            classicGlobalLexical.add(statement.id.name);
            classicGlobalLexicalStates.set(statement.id.name, 'truthy');
        } else if (statement.type === 'FunctionDeclaration' && statement.id
                && GLOBAL_IDENTIFIER_NAMES.has(statement.id.name)) {
            classicGlobalObjectStates.set(statement.id.name, 'truthy');
        }
    }
    for (const [name, state] of program.objectStates) {
        if (!classicGlobalLexical.has(name)) {
            classicGlobalObjectStates.set(name, state);
        }
    }
}

function isSelfAlias(left, right, scope) {
    if (!left || !right) return false;
    if (left.type === 'Identifier' && left.name === 'C' && writesCueMapName(scope, 'C')
            && memberTargetsCueMap(right, scope)) return true;
    if (right.type === 'Identifier' && right.name === 'C' && writesCueMapName(scope, 'C')) {
        return (left.type === 'Identifier' && left.name === 'C') || memberTargetsCueMap(left, scope);
    }
    return memberTargetsCueMap(left, scope) && memberTargetsCueMap(right, scope);
}

function assignmentWritesCueMap(operator) {
    return operator !== '||=' && operator !== '??=';
}

function createScanner(body) {
    const hits = [];
    const externals = [];
    const functionRanges = [];

    function addHit(node, stmt) {
        hits.push({ line: node.loc.start.line, offset: node.start, stmt: stmt || sourceText(body, node) });
    }

    function addExternal(node, kind) {
        externals.push({
            line: node.loc.start.line,
            offset: node.start,
            kind,
            stmt: sourceText(body, node),
        });
    }

    function checkTarget(node, scope, stmt) {
        if (!node) return;
        if (node.type === 'Identifier') {
            if (node.name === 'C' && writesCueMapName(scope, 'C')) {
                hits.push({ line: node.loc.start.line, offset: node.start, stmt: stmt || sourceText(body, node) });
            }
        } else if (node.type === 'MemberExpression') {
            if (memberTargetsCueMap(node, scope)) {
                hits.push({ line: node.loc.start.line, offset: node.start, stmt: stmt || sourceText(body, node) });
            }
        } else if (node.type === 'ObjectPattern') {
            for (const property of node.properties) {
                checkTarget(property.type === 'RestElement' ? property.argument : property.value,
                            scope, stmt);
            }
        } else if (node.type === 'ArrayPattern') {
            for (const element of node.elements) checkTarget(element, scope, stmt);
        } else if (node.type === 'AssignmentPattern') {
            checkTarget(node.left, scope, stmt);
        } else if (node.type === 'RestElement') {
            checkTarget(node.argument, scope, stmt);
        }
    }

    function visitFunction(node, parent, declaration, immediatelyInvoked = false) {
        if (!immediatelyInvoked) functionRanges.push({ start: node.start, end: node.end });
        if (declaration && node.id && node.id.name === 'C' && writesCueMapName(parent, 'C')) {
            hits.push({ line: node.id.loc.start.line, offset: node.id.start, stmt: `function ${node.id.name}`, deferred: false });
        }
        const fnScope = new Scope(parent, 'function', node.type !== 'ArrowFunctionExpression');
        if (node.body && node.body.type === 'BlockStatement') {
            fnScope.strict = fnScope.strict || hasUseStrict(node.body.body);
        }
        if (node.id) fnScope.shadow(node.id.name);
        for (const param of node.params) declarePattern(param, fnScope);
        for (const param of node.params) visit(param, fnScope);
        if (node.body.type === 'BlockStatement') {
            for (const statement of node.body.body) collectVarDeclarations(statement, fnScope);
            const bodyScope = new Scope(fnScope, 'block');
            predeclareBlock(node.body, bodyScope);
            for (const statement of node.body.body) visit(statement, bodyScope);
        } else {
            visit(node.body, fnScope);
        }
    }

    function visitClass(node, parent, declaration) {
        if (declaration && node.id && node.id.name === 'C' && writesCueMapName(parent, 'C')) {
            hits.push({ line: node.id.loc.start.line, offset: node.id.start, stmt: `class ${node.id.name}`, deferred: false });
        }
        const classScope = new Scope(parent, 'class', true);
        if (node.id) classScope.shadow(node.id.name);
        if (node.superClass) visit(node.superClass, classScope);
        for (const element of node.body.body) visit(element, classScope);
    }

    function visitVariableDeclaration(node, scope, forceWrite = false) {
        const targetScope = node.kind === 'var' ? nearestVarScope(scope) : scope;
        for (const declarator of node.declarations) {
            declarePattern(declarator.id, targetScope, node.kind === 'var');
            if (node.kind === 'const' && declarator.id.type === 'Identifier') {
                targetScope.constants.set(
                    declarator.id.name, stringValue(declarator.init, scope));
            }
            const shouldWrite = forceWrite || node.kind !== 'var' || declarator.init !== null;
            if (shouldWrite && !(node.kind === 'var' && isSelfAlias(
                    declarator.id, declarator.init, scope))) {
                for (const id of patternIdentifiers(declarator.id)) {
                    if (id.name === 'C' && writesCueMapName(scope, 'C')) {
                        hits.push({ line: id.loc.start.line, offset: id.start, stmt: `${node.kind} C` });
                    }
                }
            }
            visit(declarator.id, scope);
            if (declarator.init) visit(declarator.init, scope);
            if (declarator.id.type === 'Identifier'
                    && !(node.kind === 'var' && targetScope.type === 'program'
                        && !targetScope.isModule && declarator.init === null)) {
                updateObjectState(declarator.id.name, declarator.init, targetScope, '=');
            }
        }
    }

    function visit(node, scope) {
        if (!node || typeof node !== 'object') return;
        switch (node.type) {
            case 'ImportDeclaration':
                addExternal(node, 'import');
                return;
            case 'ImportExpression':
                addExternal(node, 'dynamic import');
                visit(node.source, scope);
                if (node.options) visit(node.options, scope);
                return;
            case 'ExportAllDeclaration':
                addExternal(node, 'export-from');
                visit(node.source, scope);
                return;
            case 'ExportNamedDeclaration':
                if (node.source) {
                    addExternal(node, 'export-from');
                    visit(node.source, scope);
                } else if (node.declaration) {
                    visit(node.declaration, scope);
                }
                return;
            case 'Program':
                for (const statement of node.body) visit(statement, scope);
                return;
            case 'BlockStatement': {
                const blockScope = new Scope(scope, 'block');
                predeclareBlock(node, blockScope);
                for (const statement of node.body) visit(statement, blockScope);
                return;
            }
            case 'FunctionDeclaration':
                visitFunction(node, scope, true);
                return;
            case 'FunctionExpression':
            case 'ArrowFunctionExpression':
                visitFunction(node, scope, false);
                return;
            case 'ClassDeclaration':
                visitClass(node, scope, true);
                return;
            case 'ClassExpression':
                visitClass(node, scope, false);
                return;
            case 'VariableDeclaration':
                visitVariableDeclaration(node, scope);
                return;
            case 'CallExpression':
                if (callWritesGlobalCue(node, scope)) {
                    addHit(node, sourceText(body, node));
                }
                if (node.callee && ['FunctionExpression', 'ArrowFunctionExpression'].includes(node.callee.type)) {
                    visitFunction(node.callee, scope, false, true);
                } else {
                    visit(node.callee, scope);
                }
                for (const arg of node.arguments) visit(arg, scope);
                return;
            case 'AssignmentExpression':
                if (assignmentWritesCueMap(node.operator)
                        && (node.operator !== '=' || !isSelfAlias(node.left, node.right, scope))) {
                    checkTarget(node.left, scope, sourceText(body, node));
                }
                visit(node.left, scope);
                visit(node.right, scope);
                if (node.left.type === 'Identifier') {
                    updateObjectState(node.left.name, node.right, scope, node.operator);
                }
                return;
            case 'UpdateExpression':
                checkTarget(node.argument, scope);
                visit(node.argument, scope);
                if (node.argument.type === 'Identifier') {
                    updateObjectState(node.argument.name, null, scope, 'update');
                }
                return;
            case 'UnaryExpression':
                if (node.operator === 'delete') checkTarget(node.argument, scope);
                visit(node.argument, scope);
                return;
            case 'SwitchStatement': {
                visit(node.discriminant, scope);
                const switchScope = new Scope(scope, 'block');
                for (const switchCase of node.cases) {
                    for (const statement of switchCase.consequent) {
                        predeclareStatement(statement, switchScope);
                    }
                }
                for (const switchCase of node.cases) {
                    if (switchCase.test) visit(switchCase.test, switchScope);
                    for (const statement of switchCase.consequent) visit(statement, switchScope);
                }
                return;
            }
            case 'ForStatement': {
                const loopScope = node.init && node.init.type === 'VariableDeclaration'
                    && node.init.kind !== 'var' ? new Scope(scope, 'block') : scope;
                if (loopScope !== scope && node.init) {
                    for (const declarator of node.init.declarations) {
                        declarePattern(declarator.id, loopScope);
                    }
                }
                if (node.init) visit(node.init, loopScope);
                if (node.test) visit(node.test, loopScope);
                if (node.update) visit(node.update, loopScope);
                visit(node.body, loopScope);
                return;
            }
            case 'ForInStatement':
            case 'ForOfStatement': {
                const loopScope = node.left.type === 'VariableDeclaration'
                    && node.left.kind !== 'var' ? new Scope(scope, 'block') : scope;
                if (loopScope !== scope && node.left.type === 'VariableDeclaration') {
                    for (const declarator of node.left.declarations) {
                        declarePattern(declarator.id, loopScope);
                    }
                }
                if (node.left.type === 'VariableDeclaration') {
                    visitVariableDeclaration(node.left, loopScope, true);
                } else {
                    checkTarget(node.left, loopScope);
                    visit(node.left, loopScope);
                }
                visit(node.right, loopScope);
                visit(node.body, loopScope);
                return;
            }
            case 'CatchClause': {
                const catchScope = new Scope(scope, 'block');
                if (node.param) declarePattern(node.param, catchScope);
                if (node.param) visit(node.param, catchScope);
                visit(node.body, catchScope);
                return;
            }
            case 'ClassBody':
                for (const element of node.body) visit(element, scope);
                return;
            case 'StaticBlock': {
                const staticScope = new Scope(scope, 'static', true);
                for (const statement of node.body) collectVarDeclarations(statement, staticScope);
                const blockScope = new Scope(staticScope, 'block');
                predeclareBlock(node, blockScope);
                for (const statement of node.body) visit(statement, blockScope);
                return;
            }
            case 'MethodDefinition':
            case 'PropertyDefinition':
                if (node.computed) visit(node.key, scope);
                visit(node.value, scope);
                return;
            case 'Property':
                if (node.computed) visit(node.key, scope);
                visit(node.value, scope);
                return;
            default:
                for (const [key, value] of Object.entries(node)) {
                    if (['start', 'end', 'loc'].includes(key)) continue;
                    if (Array.isArray(value)) {
                        for (const child of value) visit(child, scope);
                    } else if (value && typeof value === 'object') {
                        visit(value, scope);
                    }
                }
        }
    }

    return { hits, externals, functionRanges, visit };
}

try {
    const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
    cueMapGlobal = payload.cue_map_global !== false;
    const hits = [];
    const externals = [];
    for (const script of payload.scripts) {
        const sourceType = script.source_type === 'module' ? 'module' : 'script';
        const ast = acorn.parse(script.body, {
            ecmaVersion: 'latest',
            sourceType,
            allowReturnOutsideFunction: true,
            allowAwaitOutsideFunction: true,
            allowHashBang: true,
            locations: true,
        });
        const scanner = createScanner(script.body);
        const program = new Scope(null, 'program');
        for (const name of classicGlobalLexical) {
            program.bindings.add(name);
            program.lexicalBindings.add(name);
        }
        for (const [name, state] of classicGlobalLexicalStates) {
            if (classicGlobalLexical.has(name)) program.objectStates.set(name, state);
        }
        for (const [name, value] of classicGlobalConstants) program.constants.set(name, value);
        program.strict = hasUseStrict(ast.body) || sourceType === 'module';
        program.isModule = sourceType === 'module';
        program.cueMapModule = sourceType === 'module' && !!script.contains_cue_map;
        program.bindsThis = sourceType === 'module';
        predeclareBlock(ast, program);
        scanner.visit(ast, program);
        if (sourceType === 'script') persistClassicGlobals(ast, program);
        const scanFrom = Number.isFinite(Number(script.scan_from)) ? Number(script.scan_from) : 0;
        let scanOffset = 0;
        let codePoints = 0;
        for (const char of script.body) {
            if (codePoints >= scanFrom) break;
            scanOffset += char.length;
            codePoints += 1;
        }
        const annotatedHits = scanner.hits.map(hit => ({
            ...hit,
            deferred: hit.deferred === true || scanner.functionRanges.some(
                range => hit.offset >= range.start && hit.offset < range.end),
        }));
        hits.push(...annotatedHits.filter(hit => hit.offset >= scanOffset || hit.deferred)
            .map(hit => ({ ...hit, script: script.index })));
        const includeAllExternal = !!script.contains_cue_map || scanFrom === 0;
        externals.push(...scanner.externals.filter(item =>
            includeAllExternal || item.kind === 'dynamic import')
            .map(item => ({ ...item, script: script.index })));
    }
    process.stdout.write(JSON.stringify({ hits, external: externals }));
} catch (error) {
    fail(`CUE-MAP 后续脚本解析失败：${error.message}`);
}
